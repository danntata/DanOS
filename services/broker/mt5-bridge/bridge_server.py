"""The bridge, running INSIDE the Wine prefix beside terminal64.exe.

This is the only process in DanOS that imports MetaTrader5, and the only one
that has to be Windows Python. Everything upstream talks to it over seven HTTP
endpoints and never learns whether Wine is underneath - which is the whole of
the environment-agnosticism: Wine is a host detail, not an API difference.

WHY NOT RPyC ANY MORE: allow_all_attrs is remote code execution on the process
holding the broker credentials. Seven endpoints mean an attacker who owns this
wire can place an order - bad - but cannot read the vault or pivot to the host.

THE ACCOUNT GUARD IS NOT HERE. It lives on the DanOS side, in
AccountBoundBroker, and it stays there. Two implementations of the rule that
matters most would drift, and only one of them holds the mandate.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

log = logging.getLogger("danos.bridge")

MAGIC = 20260801
TRADE_RETCODE_DONE = 10009
IDEMPOTENCY_TTL_SECONDS = 24 * 3600

RETCODE_MEANINGS: dict[int, str] = {
    10004: "requote",
    10006: "request rejected",
    10013: "invalid request",
    10014: "invalid volume",
    10015: "invalid price",
    10016: "invalid stops",
    10018: "market closed",
    10019: "insufficient funds",
    10027: "AUTOTRADING DISABLED in the terminal",
}


class BridgeError(HTTPException):
    """An HTTPException that carries its machine-readable kind as a FIELD.

    The kind was originally smuggled through `detail` as a dict. That works at
    runtime - FastAPI does not care - but `detail` is typed `str`, so the
    handler's `isinstance(detail, dict)` branch was unreachable as far as the
    type checker was concerned, and a reader had to know the convention.

    'unreachable' and 'rejected' demand opposite responses from the client, so
    the discriminator deserves to be a real attribute rather than a shape the
    two ends have to agree about informally.
    """

    def __init__(self, status_code: int, *, kind: str, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.kind = kind


def create_bridge_app(mt5: Any, *, token: str, broker_label: str) -> FastAPI:
    if not token.strip():
        msg = "the bridge refuses to serve without a token"
        raise ValueError(msg)

    app = FastAPI(title="DanOS MT5 bridge", version="0.1.0")
    # idempotency_key -> (recorded fill, monotonic timestamp)
    fills: dict[str, tuple[dict[str, Any], float]] = {}

    def require_token(authorization: str = Header(default="")) -> None:
        supplied = authorization.removeprefix("Bearer ").strip()
        # compare_digest, not ==: string comparison short-circuits on the first
        # differing byte and leaks the prefix through timing.
        if not supplied or not secrets.compare_digest(supplied, token):
            # No echo of what was supplied. An error body that quotes the bad
            # token puts it in the caller's logs.
            raise HTTPException(status_code=401, detail="bad or missing bearer token")

    guard = [Depends(require_token)]

    @app.get("/health", dependencies=guard)
    def health() -> dict[str, Any]:
        info = mt5.terminal_info()
        acct = mt5.account_info()
        return {
            "connected": bool(info and getattr(info, "connected", False)),
            "logged_in": acct is not None,
            # The one that actually decides whether an order will be accepted.
            "autotrading": bool(info and getattr(info, "trade_allowed", False)),
            "login": str(acct.login) if acct else None,
            "server": getattr(acct, "server", None) if acct else None,
            "terminal_build": getattr(info, "build", None) if info else None,
        }

    @app.post("/connect", dependencies=guard)
    def connect() -> dict[str, Any]:
        return health()

    @app.post("/close", dependencies=guard)
    def close() -> dict[str, str]:
        # The terminal stays up. Closing it here would mean a client restart
        # costs a manual login.
        return {"status": "ok"}

    @app.get("/account", dependencies=guard)
    def account() -> dict[str, Any]:
        acct = mt5.account_info()
        if acct is None:
            raise _unavailable("terminal is not logged in")
        return {
            "login": str(acct.login),
            "server": acct.server,
            "currency": acct.currency,
            "balance": str(acct.balance),
            "equity": str(acct.equity),
            "margin_used": str(getattr(acct, "margin", 0)),
            "margin_free": str(getattr(acct, "margin_free", 0)),
        }

    @app.get("/positions", dependencies=guard)
    def positions() -> list[dict[str, Any]]:
        raw = mt5.positions_get()
        if raw is None:
            return []
        return [
            {
                "ticket": str(p.ticket),
                "symbol": p.symbol,
                "side": "buy" if int(p.type) == 0 else "sell",
                "volume": str(p.volume),
                "open_price": str(p.price_open),
                "stop_loss": str(p.sl) if getattr(p, "sl", 0) else None,
                "take_profit": str(p.tp) if getattr(p, "tp", 0) else None,
                "opened_at": datetime.fromtimestamp(int(p.time), tz=UTC).isoformat(),
                "unrealised": str(getattr(p, "profit", 0)),
            }
            for p in raw
        ]

    @app.get("/tick/{symbol}", dependencies=guard)
    def tick(symbol: str) -> dict[str, float]:
        """Read-only. Exists so the smoke rig can place a stop the venue will
        accept - a placeholder stop is rejected with retcode 10016 and proves
        nothing about the venue."""
        t = mt5.symbol_info_tick(symbol)
        if t is None:
            raise _unavailable(f"no tick for {symbol}; is it in Market Watch?")
        return {"bid": float(t.bid), "ask": float(t.ask)}

    @app.post("/place", dependencies=guard)
    def place(body: dict[str, Any]) -> dict[str, Any]:
        key = str(body.get("idempotency_key", ""))
        if len(key) < 8:
            raise HTTPException(status_code=400, detail="idempotency_key is required")

        _expire(fills)
        if key in fills:
            # The caller's first attempt DID land; its reply was lost. Replaying
            # the recorded answer is the whole reason this map exists.
            log.warning("replaying recorded fill for key %s", key[:8])
            return {"fill": fills[key][0], "replayed": True}

        intent = body["order"]["intent"]
        symbol = intent["symbol"]
        t = mt5.symbol_info_tick(symbol)
        if t is None:
            raise _unavailable(f"no tick for {symbol}; is it in Market Watch?")

        is_buy = intent["side"] == "buy"
        price = float(t.ask if is_buy else t.bid)
        request = {
            "action": 1,  # TRADE_ACTION_DEAL
            "symbol": symbol,
            "volume": float(intent["volume"]),
            "type": 0 if is_buy else 1,
            "price": price,
            "sl": float(intent["stop_loss"]),
            "tp": float(intent["take_profit"]) if intent.get("take_profit") else 0.0,
            "deviation": 20,
            "magic": MAGIC,
            "comment": f"danos:{intent['strategy']}"[:31],  # MT5 truncates at 31
            "type_time": 0,
            "type_filling": 1,  # IOC - broader venue support than FOK
        }

        result = mt5.order_send(request)
        if result is None:
            code, text = mt5.last_error()
            raise _unavailable(f"order_send returned nothing: {code} {text}")

        retcode = int(result.retcode)
        if retcode != TRADE_RETCODE_DONE:
            meaning = RETCODE_MEANINGS.get(retcode, "unmapped retcode")
            # A venue rejection is a DECISION, not a blip: 'rejected' tells the
            # client not to retry. It is also deliberately NOT recorded in the
            # idempotency map - a later legitimate retry must be free to place.
            raise BridgeError(422, kind="rejected", detail=f"retcode {retcode} - {meaning}")

        acct = mt5.account_info()
        fill = {
            "symbol": symbol,
            "side": intent["side"],
            "volume": str(intent["volume"]),
            "fill_price": str(result.price),
            "expected_price": str(price),
            "slippage_bps": _slippage_bps(price, float(result.price), is_buy=is_buy),
            "broker_order_id": str(result.order),
            "broker": broker_label,
            "account_login": str(acct.login) if acct else "unknown",
            "fee": str(abs(Decimal(str(getattr(result, "commission", 0) or 0)))),
            "mode": intent["mode"],
            "filled_at": datetime.now(UTC).isoformat(),
        }
        fills[key] = (fill, time.monotonic())
        return {"fill": fill, "replayed": False}

    @app.post("/flatten_all", dependencies=guard)
    def flatten_all() -> dict[str, Any]:
        closed: list[dict[str, Any]] = []
        for p in mt5.positions_get() or []:
            t = mt5.symbol_info_tick(p.symbol)
            if t is None:
                continue
            is_long = int(p.type) == 0
            result = mt5.order_send(
                {
                    "action": 1,
                    "position": int(p.ticket),
                    "symbol": p.symbol,
                    "volume": float(p.volume),
                    "type": 1 if is_long else 0,  # opposite side closes
                    "price": float(t.bid if is_long else t.ask),
                    "deviation": 20,
                    "magic": MAGIC,
                    "type_time": 0,
                    "type_filling": 1,
                }
            )
            if result is not None and int(result.retcode) == TRADE_RETCODE_DONE:
                acct = mt5.account_info()
                closed.append(
                    {
                        "symbol": p.symbol,
                        "side": "sell" if is_long else "buy",
                        "volume": str(p.volume),
                        "fill_price": str(result.price),
                        "expected_price": str(result.price),
                        "slippage_bps": 0.0,
                        "broker_order_id": str(result.order),
                        "broker": broker_label,
                        "account_login": str(acct.login) if acct else "unknown",
                        "fee": "0",
                        "mode": "demo",
                        "filled_at": datetime.now(UTC).isoformat(),
                    }
                )
        return {"fills": closed}

    @app.exception_handler(HTTPException)
    async def _errors(request: Any, exc: HTTPException) -> JSONResponse:
        # A BridgeError names its own kind; anything else is classified by
        # status so the client always gets a discriminator to branch on.
        kind = getattr(exc, "kind", None) or _kind_for(exc.status_code)
        return JSONResponse(
            status_code=exc.status_code,
            content={"kind": kind, "detail": str(exc.detail)},
        )

    return app


def _kind_for(status: int) -> str:
    if status == 401:
        return "unauthorised"
    if status == 422:
        return "rejected"
    if status == 503:
        return "unavailable"
    return "internal"


def _unavailable(detail: str) -> BridgeError:
    return BridgeError(503, kind="unavailable", detail=detail)


def _slippage_bps(expected: float, actual: float, *, is_buy: bool) -> float:
    """Signed. Negative is in your favour, whichever way the trade points."""
    if expected == 0:
        return 0.0
    raw = (actual - expected) / expected * 10_000
    return round(raw if is_buy else -raw, 4)


def _expire(fills: dict[str, tuple[dict[str, Any], float]]) -> None:
    cutoff = time.monotonic() - IDEMPOTENCY_TTL_SECONDS
    for key in [k for k, (_, ts) in fills.items() if ts < cutoff]:
        del fills[key]


def main() -> None:  # pragma: no cover - the in-Wine entrypoint
    import MetaTrader5  # type: ignore[import-not-found]
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    token = os.environ.get("DANOS_MT5_TOKEN", "").strip()
    if not token:
        raise SystemExit("FATAL: DANOS_MT5_TOKEN is not set. The bridge will not serve.")
    if not MetaTrader5.initialize():
        raise SystemExit(f"FATAL: MetaTrader5.initialize() failed: {MetaTrader5.last_error()}")

    label = f"mt5:{os.environ.get('DANOS_MT5_SERVER', 'unknown')}"
    uvicorn.run(
        create_bridge_app(MetaTrader5, token=token, broker_label=label),
        # 0.0.0.0 inside the container is fine: the port is never published,
        # and on the Mac rig the listener is bound to the Tailscale address.
        host=os.environ.get("DANOS_BRIDGE_HOST", "0.0.0.0"),  # noqa: S104
        port=int(os.environ.get("DANOS_BRIDGE_PORT", "8084")),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
