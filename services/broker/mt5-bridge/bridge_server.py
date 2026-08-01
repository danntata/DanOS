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

import hashlib
import json
import logging
import os
import secrets
import threading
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
MAX_KEY_LENGTH = 128
MIN_KEY_LENGTH = 8

# A ceiling on one /bars request. Kronos looks at a few hundred candles; an
# unbounded limit is a way for a caller to ask the terminal for a decade of
# M1 and stall the single-threaded bridge for everyone else.
MAX_BARS = 5000
# A ceiling on remembered fills. 24h at a 15-minute cadence over a
# 20-symbol universe is ~2k; 10k leaves headroom without letting a
# hostile caller grow the map without bound.
MAX_TRACKED_FILLS = 10_000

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

    # No /docs, /redoc or /openapi.json. Those routes are added by FastAPI
    # itself and never carried the auth dependency, so an unauthenticated
    # scanner was handed the complete order-placing surface.
    app = FastAPI(
        title="DanOS MT5 bridge",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # idempotency_key -> (recorded fill | None, order fingerprint, timestamp).
    # A None fill means IN FLIGHT: reserved before order_send, filled in after.
    fills: dict[str, tuple[dict[str, Any] | None, str, float]] = {}
    # place() is a sync def, so FastAPI runs it in the anyio threadpool - up to
    # 40 genuinely concurrent workers. Every read-modify-write of `fills` is
    # under this lock.
    lock = threading.Lock()

    def require_token(authorization: str = Header(default="")) -> None:
        supplied = authorization.removeprefix("Bearer ").strip()
        # compare_digest, not ==: string comparison short-circuits on the first
        # differing byte and leaks the prefix through timing.
        #
        # BYTES, not str. HTTP headers are latin-1 decoded, so a single high
        # byte produces a non-ASCII str and compare_digest raises TypeError -
        # which is not an HTTPException, so it became a 500 with a full
        # traceback, unauthenticated and infinitely repeatable.
        if not supplied or not secrets.compare_digest(
            supplied.encode("utf-8", "surrogateescape"),
            token.encode("utf-8", "surrogateescape"),
        ):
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

    # Read off the injected module rather than hardcoding MetaTrader's integer
    # encoding (M5 is 5 but H1 is 16385). A fake in tests declares the same
    # attributes, so the mapping is exercised rather than mocked away.
    timeframes = {
        name: getattr(mt5, attr)
        for name, attr in (
            ("1m", "TIMEFRAME_M1"),
            ("5m", "TIMEFRAME_M5"),
            ("15m", "TIMEFRAME_M15"),
            ("30m", "TIMEFRAME_M30"),
            ("1h", "TIMEFRAME_H1"),
            ("4h", "TIMEFRAME_H4"),
            ("1d", "TIMEFRAME_D1"),
        )
        if hasattr(mt5, attr)
    }

    @app.get("/bars/{symbol}", dependencies=guard)
    def bars(symbol: str, timeframe: str = "5m", limit: int = 300) -> list[dict[str, Any]]:
        """Candles from the VENUE WE EXECUTE ON.

        A separate market-data vendor means the bars the desk reasons about and
        the prices it gets filled at come from two different sources that agree
        most of the time. The disagreements are the interesting ones and they
        surface as unexplained slippage, so the feed is the broker.

        THE FORMING BAR IS EXCLUDED. copy_rates_from_pos(.., 0, n) includes the
        candle currently being built, whose close is just the last tick and
        whose high and low will still move. A forecast fitted on it is fitted
        partly on a bar that has not happened, and it changes underneath you
        between one tick and the next.
        """
        if timeframe not in timeframes:
            raise HTTPException(
                status_code=400,
                detail=f"unknown timeframe {timeframe!r}; known: {sorted(timeframes)}",
            )
        if not 1 <= limit <= MAX_BARS:
            raise HTTPException(status_code=400, detail=f"limit must be 1-{MAX_BARS}")

        # Start at index 1, not 0: index 0 IS the forming bar.
        rows = mt5.copy_rates_from_pos(symbol, timeframes[timeframe], 1, limit)
        if rows is None or len(rows) == 0:
            raise _unavailable(
                f"no bars for {symbol} {timeframe}; is it in Market Watch?"
            )
        return [
            {
                # Epoch seconds, UTC. MetaTrader reports bar time in the
                # SERVER's timezone, which for IC Markets is not UTC - passing
                # it through as a naive local timestamp would shift every
                # candle by the broker's DST offset.
                "ts": int(r["time"]),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": float(r["tick_volume"]),
            }
            # copy_rates_from_pos returns oldest-first already, which is what
            # the store and the forecaster both want.
            for r in rows
        ]

    @app.post("/place", dependencies=guard)
    def place(body: dict[str, Any]) -> dict[str, Any]:
        key = str(body.get("idempotency_key", ""))
        if not MIN_KEY_LENGTH <= len(key) <= MAX_KEY_LENGTH:
            # A ceiling as well as a floor: entries live 24 hours, so an
            # unbounded key is a memory sink an unauthenticated-adjacent caller
            # controls.
            raise HTTPException(
                status_code=400,
                detail=f"idempotency_key must be {MIN_KEY_LENGTH}-{MAX_KEY_LENGTH} chars",
            )

        order = body.get("order")
        if not isinstance(order, dict) or not isinstance(order.get("intent"), dict):
            raise HTTPException(status_code=400, detail="order.intent is required")
        intent = order["intent"]
        fingerprint = _fingerprint(intent)

        # RESERVE BEFORE SENDING, under the lock.
        #
        # The original code checked `key in fills` and wrote `fills[key]` with
        # the blocking order_send in between. place() is a sync def, so FastAPI
        # runs it in the threadpool and two same-key requests raced straight
        # through the gap - two live tickets for one intent, both reporting
        # replayed=False. That is reachable from the CLIENT'S OWN retry when a
        # venue is slower than the client timeout, which is precisely the case
        # the key exists for.
        with lock:
            _expire(fills)
            existing = fills.get(key)
            if existing is not None:
                recorded, seen_fingerprint, _ = existing
                if seen_fingerprint != fingerprint:
                    # Same key, different order. Returning the recorded fill
                    # would report a success for an order never sent.
                    raise BridgeError(
                        409,
                        kind="key_reused",
                        detail="that idempotency key was issued for a different order",
                    )
                if recorded is None:
                    # Still in flight. NOT "not placed" - the outcome is
                    # genuinely unknown, and saying either would be a guess.
                    raise BridgeError(
                        409,
                        kind="in_flight",
                        detail="that key is being placed right now; reconcile before retrying",
                    )
                log.warning("replaying recorded fill for key %s", key[:4])
                return {"fill": recorded, "replayed": True}

            if len(fills) >= MAX_TRACKED_FILLS:
                raise _unavailable("idempotency table is full; the bridge needs a restart")
            fills[key] = (None, fingerprint, time.monotonic())

        try:
            return _do_place(key, fingerprint, intent)
        except BridgeError as exc:
            with lock:
                # A REJECTION releases the key: the venue decided, nothing is
                # outstanding, and a later legitimate retry must be free to
                # place. An "unavailable" from order_send returning None does
                # NOT release it - that is the ambiguous case, and forgetting
                # it would let the retry double-send.
                if exc.kind == "rejected":
                    fills.pop(key, None)
            raise
        except BaseException:
            with lock:
                fills.pop(key, None)
            raise

    def _do_place(key: str, fingerprint: str, intent: dict[str, Any]) -> dict[str, Any]:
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
        with lock:
            fills[key] = (fill, fingerprint, time.monotonic())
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


def _expire(fills: dict[str, tuple[dict[str, Any] | None, str, float]]) -> None:
    """Caller MUST hold the lock. Building the key list first rather than
    deleting while iterating: two threads listing the same expired key both
    reached del and one raised KeyError, on the order path."""
    cutoff = time.monotonic() - IDEMPOTENCY_TTL_SECONDS
    for key in [k for k, (_, _, ts) in fills.items() if ts < cutoff]:
        fills.pop(key, None)


def _fingerprint(intent: dict[str, Any]) -> str:
    """Identify the ORDER a key was issued for.

    Without this the map is keyed on a string alone, so a key reused for a
    different symbol or size is answered with the recorded fill - a success
    for an order that was never sent, which the desk then records as real.
    """
    canonical = json.dumps(intent, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def main() -> None:  # pragma: no cover - the in-Wine entrypoint
    import MetaTrader5  # type: ignore[import-not-found]
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    token = os.environ.get("DANOS_MT5_TOKEN", "").strip()
    if not token:
        raise SystemExit("FATAL: DANOS_MT5_TOKEN is not set. The bridge will not serve.")
    # THE PATH IS NOT OPTIONAL UNDER WINE. Bare initialize() searches the
    # Windows registry and the usual install locations; in a Wine prefix it
    # finds neither and fails with
    #
    #   (-10003, 'IPC initialize failed, MetaTrader 5 x64 not found')
    #
    # which reads as "not installed" while the terminal is running in front of
    # you. With an explicit path the same call returns (1, 'Success').
    terminal = os.environ.get("DANOS_MT5_TERMINAL", r"C:\Program Files\MetaTrader 5\terminal64.exe")
    if not MetaTrader5.initialize(path=terminal):
        raise SystemExit(
            f"FATAL: MetaTrader5.initialize(path={terminal!r}) failed: "
            f"{MetaTrader5.last_error()}. Is the terminal RUNNING and logged in?"
        )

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
