"""Mt5RestBridge: BrokerAdapter over HTTP.

Replaces RPyC. RPyC's allow_all_attrs is effectively remote code execution on
the process holding the broker credentials - tolerable only while the port is
unpublished, which stops being true the moment MT5 lives on another host.

This carries exactly the seven BrokerAdapter operations and nothing else. An
attacker who owns this wire can place an order, which is bad; they cannot read
the vault or pivot to the host, which is the difference that matters.

THE SAFETY RULES STAY ON THIS SIDE. AccountBoundBroker still rechecks the
login before every send. The bridge does not enforce its own account binding:
two implementations of the rule that matters most would drift, and the desk is
the one holding the mandate.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from danos_contracts import new_id
from danos_contracts.events import Fill, OrderValidated

from danos_broker.adapter import (
    AccountInfo,
    AccountMismatchError,
    BrokerError,
    BrokerUnavailableError,
    Position,
)
from danos_broker.wire import (
    AccountPayload,
    FillPayload,
    FlattenResponse,
    HealthPayload,
    PlaceRequest,
    PlaceResponse,
    PositionPayload,
)

log = logging.getLogger("danos.broker.rest")


class BridgeOutcomeUnknownError(BrokerUnavailableError):
    """The bridge could not say whether the order was placed.

    A subclass of BrokerUnavailableError so existing handling still treats it
    as a staleness condition - but a distinct type so the ONE retry in place()
    can refuse it specifically. "Unknown" and "did not arrive" look the same
    from the caller and mean opposite things for a retry.
    """


TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class Mt5RestBridge:
    name = "mt5"

    def __init__(
        self,
        base_url: str,
        *,
        token: str,
        expected_login: str,
        staleness_seconds: float = 120.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not token.strip():
            # No unauthenticated mode, even on the compose-internal path. An
            # auth behaviour that differs between dev and prod means the
            # untested one is prod.
            msg = "Mt5RestBridge requires a bearer token"
            raise ValueError(msg)
        self._base = base_url.rstrip("/")
        self._token = token
        self.expected_login = str(expected_login)
        self._staleness_seconds = staleness_seconds
        self._client = client
        self._owns_client = client is None
        self._last_ok: float | None = None

    # ── staleness ───────────────────────────────────────────────────────────
    def _touch(self) -> None:
        self._last_ok = time.monotonic()

    @property
    def seconds_since_last_success(self) -> float:
        """inf when we have never heard from it. Never having made contact and
        having lost contact warrant the same distrust."""
        return float("inf") if self._last_ok is None else time.monotonic() - self._last_ok

    @property
    def is_stale(self) -> bool:
        return self.seconds_since_last_success > self._staleness_seconds

    # ── transport ───────────────────────────────────────────────────────────
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT)
        return self._client

    async def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            resp = await self._http().request(
                method,
                f"{self._base}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as exc:
            # Unreachable, NOT rejected. The desk demotes on the first and
            # records a decision on the second.
            msg = f"bridge unreachable at {self._base}{path}: {type(exc).__name__}"
            raise BrokerUnavailableError(msg) from exc

        if resp.status_code >= httpx.codes.BAD_REQUEST:
            # Status and path only. Some gateways echo the request - including
            # the Authorization header - back in the error body.
            kind, detail = "unknown", ""
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                kind = str(body.get("kind", "unknown"))
                # The detail is SERVER-generated - a mapped retcode, not an echo
                # of the request - so it carries no secret and it is the only
                # thing that tells an operator WHY. Without it, "HTTP 422
                # (rejected)" sent someone to curl to discover "market closed".
                detail = str(body.get("detail", ""))[:200]
            msg = f"bridge returned HTTP {resp.status_code} ({kind}) from {path}"
            if detail:
                msg = f"{msg}: {detail}"
            if kind == "in_flight":
                # The outcome is genuinely UNKNOWN: another attempt with this
                # key is mid-send. Retrying is the double-send the key exists to
                # prevent, and calling it a rejection would tell the desk
                # nothing was placed when something may have been. Raised as a
                # dedicated type so `place` cannot retry it by accident.
                raise BridgeOutcomeUnknownError(
                    f"{msg}: another attempt is in flight, reconcile before retrying"
                )
            if kind in {"rejected", "key_reused"}:
                raise BrokerError(msg)
            raise BrokerUnavailableError(msg)

        self._touch()
        return resp.json()

    # ── BrokerAdapter ───────────────────────────────────────────────────────
    async def connect(self) -> None:
        health = HealthPayload.model_validate(await self._request("GET", "/health"))
        if not health.logged_in:
            msg = "MT5 terminal is not logged in"
            raise BrokerUnavailableError(msg)
        if not health.autotrading:
            msg = (
                "AutoTrading is OFF. Every order would be rejected with retcode "
                "10027 while everything else looks healthy."
            )
            raise BrokerUnavailableError(msg)

        info = await self.account()
        if info.login != self.expected_login:
            msg = (
                f"bridge is on account {info.login}, this adapter is bound to "
                f"{self.expected_login}. NOTHING was sent."
            )
            raise AccountMismatchError(msg)

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def healthy(self) -> bool:
        try:
            health = HealthPayload.model_validate(await self._request("GET", "/health"))
        except Exception:  # noqa: BLE001 - a health check that raises cannot report health
            log.warning("bridge health check failed", exc_info=True)
            return False
        return health.connected and health.logged_in and health.autotrading

    async def account(self) -> AccountInfo:
        p = AccountPayload.model_validate(await self._request("GET", "/account"))
        return AccountInfo(
            login=p.login,
            server=p.server,
            currency=p.currency,
            balance=p.balance,
            equity=p.equity,
            margin_used=p.margin_used,
            margin_free=p.margin_free,
        )

    async def positions(self) -> list[Position]:
        raw = await self._request("GET", "/positions")
        return [_to_position(PositionPayload.model_validate(item)) for item in raw]

    async def place(self, order: OrderValidated) -> Fill:
        """Place one order. Retried at most once, ALWAYS with the same key.

        The key is generated here, by the caller, because the caller is what
        retries. A timeout leaves "never arrived" and "filled, reply lost"
        indistinguishable, and a blind retry doubles a position - so the second
        attempt carries the first attempt's key and the bridge replays the
        recorded fill instead of placing again.

        A process restart loses the key, and that is correct: after a restart
        the reconciliation gate is closed and the desk must re-read positions()
        before it sends anything at all.
        """
        key = new_id()
        body = PlaceRequest(order=order.model_dump(mode="json"), idempotency_key=key).model_dump(
            mode="json"
        )

        try:
            raw = await self._request("POST", "/place", body)
        except BridgeOutcomeUnknownError:
            # NOT retried. Deliberately re-raised ahead of the retry below,
            # because BridgeOutcomeUnknownError subclasses BrokerUnavailableError
            # and would otherwise be caught by it.
            raise
        except BrokerUnavailableError:
            # ONE retry, same key. Unreachable might mean the order landed.
            log.warning("place() did not answer; retrying ONCE with the same key")
            raw = await self._request("POST", "/place", body)

        resp = PlaceResponse.model_validate(raw)
        if resp.replayed:
            log.warning(
                "bridge replayed a recorded fill for %s - the first attempt DID land",
                order.intent.symbol,
            )
        return _to_fill(resp.fill)

    async def flatten_all(self) -> list[Fill]:
        resp = FlattenResponse.model_validate(await self._request("POST", "/flatten_all", {}))
        return [_to_fill(f) for f in resp.fills]


def _to_position(p: PositionPayload) -> Position:
    return Position(
        ticket=p.ticket,
        symbol=p.symbol,
        side=p.side,
        volume=p.volume,
        open_price=p.open_price,
        stop_loss=p.stop_loss,
        take_profit=p.take_profit,
        opened_at=p.opened_at,
        unrealised=p.unrealised,
    )


def _to_fill(p: FillPayload) -> Fill:
    return Fill(
        symbol=p.symbol,
        side=p.side,
        volume=p.volume,
        fill_price=p.fill_price,
        expected_price=p.expected_price,
        slippage_bps=p.slippage_bps,
        broker_order_id=p.broker_order_id,
        broker=p.broker,
        account_login=p.account_login,
        fee=p.fee,
        mode=p.mode,
        filled_at=p.filled_at,
    )
