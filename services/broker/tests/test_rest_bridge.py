"""Mt5RestBridge, driven through httpx.MockTransport.

No network, no Wine, no terminal. Every test here drives a specific way the
bridge can misbehave, because the failure modes are the point: an adapter
that turns an unreachable venue into a plausible-looking answer is how a desk
trades on a broker it cannot actually see.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal

import httpx
import pytest
from danos_broker import AccountMismatchError, BrokerError, BrokerUnavailableError
from danos_broker.rest import BridgeOutcomeUnknownError, Mt5RestBridge
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated

TOKEN = "test-bridge-token-not-real"  # danos:allow-secret

ACCOUNT_BODY = {
    "login": "52983217",
    "server": "ICMarketsSC-Demo",
    "currency": "USD",
    "balance": "10000.00",
    "equity": "10000.00",
    "margin_used": "0",
    "margin_free": "10000.00",
}
HEALTH_BODY = {
    "connected": True,
    "logged_in": True,
    "autotrading": True,
    "login": "52983217",
    "server": "ICMarketsSC-Demo",
    "terminal_build": 4620,
}


def bridge(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    expected_login: str = "52983217",
) -> Mt5RestBridge:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Mt5RestBridge(
        "http://bridge:8084", token=TOKEN, expected_login=expected_login, client=client
    )


def responder(
    routes: dict[str, object], *, status: int = 200
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(request.url.path)
        if body is None:
            return httpx.Response(404, json={"kind": "internal", "detail": "no route"})
        return httpx.Response(status, json=body)

    return handler


class TestReadSide:
    async def test_account_is_parsed(self) -> None:
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        info = await b.account()
        assert info.login == "52983217"
        assert info.balance == Decimal("10000.00")

    async def test_positions_are_parsed(self) -> None:
        body = [
            {
                "ticket": "1",
                "symbol": "XAUUSD",
                "side": "buy",
                "volume": "0.10",
                "open_price": "3350.00",
                "stop_loss": "3340.00",
                "take_profit": None,
                "opened_at": "2026-08-01T12:00:00Z",
                "unrealised": "-2.50",
            }
        ]
        b = bridge(responder({"/positions": body}))
        positions = await b.positions()
        assert len(positions) == 1
        assert positions[0].symbol == "XAUUSD"

    async def test_healthy_requires_autotrading(self) -> None:
        """Connected and logged in is NOT healthy. Without AutoTrading every
        order is rejected with retcode 10027 while the terminal looks perfect."""
        b = bridge(responder({"/health": {**HEALTH_BODY, "autotrading": False}}))
        assert await b.healthy() is False

    async def test_healthy_when_everything_is_on(self) -> None:
        b = bridge(responder({"/health": HEALTH_BODY}))
        assert await b.healthy() is True


class TestUnreachableIsNotRejected:
    async def test_a_transport_error_is_unavailable(self) -> None:
        """Unreachable is a staleness condition; rejected is a decision the
        venue made. They demand opposite responses, so they are distinct types."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host", request=request)

        with pytest.raises(BrokerUnavailableError):
            await bridge(handler).account()

    async def test_a_500_is_unavailable(self) -> None:
        b = bridge(responder({"/account": {"kind": "internal", "detail": "boom"}}, status=500))
        with pytest.raises(BrokerUnavailableError):
            await b.account()

    async def test_healthy_never_raises(self) -> None:
        """A health check that throws cannot be used to decide whether things
        are healthy."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        assert await bridge(handler).healthy() is False


class TestStaleness:
    async def test_a_fresh_bridge_is_stale_until_it_succeeds(self) -> None:
        """Never having heard from the bridge is not the same as hearing
        recently, but it warrants the same distrust."""
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        assert b.seconds_since_last_success == float("inf")
        assert b.is_stale

    async def test_a_successful_call_clears_staleness(self) -> None:
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        await b.account()
        assert b.seconds_since_last_success < 5
        assert not b.is_stale

    async def test_a_failed_call_does_not_clear_staleness(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json=ACCOUNT_BODY)
            raise httpx.ConnectError("down", request=request)

        b = bridge(handler)
        await b.account()
        first = b.seconds_since_last_success
        with pytest.raises(BrokerUnavailableError):
            await b.account()
        assert b.seconds_since_last_success >= first, "a failure must not look like contact"


class TestTheTokenIsNotLeaked:
    async def test_it_is_sent_as_a_bearer_header_only(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization", "")
            seen["url"] = str(request.url)
            return httpx.Response(200, json=ACCOUNT_BODY)

        await bridge(handler).account()
        assert seen["auth"] == f"Bearer {TOKEN}"
        assert TOKEN not in seen["url"], "never in a URL"

    async def test_the_token_is_absent_from_error_text(self) -> None:
        b = bridge(responder({"/account": {"kind": "internal", "detail": "x"}}, status=401))
        with pytest.raises(BrokerUnavailableError) as exc:
            await b.account()
        assert TOKEN not in str(exc.value)

    def test_an_empty_token_is_refused_at_construction(self) -> None:
        """No unauthenticated mode, even on the compose-internal path. Auth
        that differs between dev and prod means the untested one is prod."""
        with pytest.raises(ValueError, match="token"):
            Mt5RestBridge("http://b", token="  ", expected_login="1")


class TestAccountBinding:
    async def test_the_wrong_account_is_refused(self) -> None:
        """The most dangerous failure available: an order filling on someone
        else's book is silent and is found on a statement weeks later."""
        b = bridge(
            responder({"/account": ACCOUNT_BODY, "/health": HEALTH_BODY}),
            expected_login="99999999",
        )
        with pytest.raises(AccountMismatchError):
            await b.connect()

    async def test_connect_refuses_when_autotrading_is_off(self) -> None:
        b = bridge(
            responder({"/account": ACCOUNT_BODY, "/health": {**HEALTH_BODY, "autotrading": False}})
        )
        with pytest.raises(BrokerUnavailableError, match="10027"):
            await b.connect()

    async def test_connect_succeeds_on_the_right_account(self) -> None:
        b = bridge(responder({"/account": ACCOUNT_BODY, "/health": HEALTH_BODY}))
        await b.connect()


FILL_BODY = {
    "fill": {
        "symbol": "XAUUSD",
        "side": "buy",
        "volume": "0.10",
        "fill_price": "3350.30",
        "expected_price": "3350.00",
        "slippage_bps": 0.9,
        "broker_order_id": "998877",
        "broker": "mt5:ICMarketsSC-Demo",
        "account_login": "52983217",
        "fee": "0.70",
        "mode": "demo",
        "filled_at": "2026-08-01T12:00:00Z",
    },
    "replayed": False,
}


def validated() -> OrderValidated:
    return OrderValidated(
        intent=OrderIntent(
            symbol="XAUUSD",
            asset_class=AssetClass.METAL,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            volume=Decimal("0.10"),
            stop_loss=Decimal("3340.00"),
            take_profit=Decimal("3370.00"),
            mode=ExecutionMode.DEMO,
            strategy="test",
            confidence=0.8,
        ),
        mandate_version=1,
        checks_passed=["symbol", "volume"],
    )


class TestPlace:
    async def test_a_fill_is_returned(self) -> None:
        b = bridge(responder({"/place": FILL_BODY}))
        fill = await b.place(validated())
        assert fill.broker_order_id == "998877"
        assert fill.fill_price == Decimal("3350.30")

    async def test_every_call_carries_an_idempotency_key(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content)["idempotency_key"])
            return httpx.Response(200, json=FILL_BODY)

        b = bridge(handler)
        await b.place(validated())
        await b.place(validated())
        assert len(seen) == 2
        assert all(len(k) >= 8 for k in seen)
        assert seen[0] != seen[1], "two distinct orders must not share a key"

    async def test_a_retry_reuses_the_same_key(self) -> None:
        """THE point of the key. A timeout leaves 'never arrived' and 'filled,
        reply lost' indistinguishable, and retrying blind doubles a position."""
        keys: list[str] = []
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            keys.append(json.loads(request.content)["idempotency_key"])
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json={**FILL_BODY, "replayed": True})

        b = bridge(handler)
        fill = await b.place(validated())
        assert calls["n"] == 2, "the timeout was retried once"
        assert keys[0] == keys[1], "the retry MUST reuse the key or it double-sends"
        assert fill.broker_order_id == "998877"

    async def test_a_rejection_is_not_retried(self) -> None:
        """A venue rejection is a decision, not a blip. Retrying it just asks
        the same question again and burns the rate limit."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(422, json={"kind": "rejected", "detail": "retcode 10027"})

        with pytest.raises(BrokerError):
            await bridge(handler).place(validated())
        assert calls["n"] == 1


class TestFlattenAll:
    async def test_it_returns_every_fill(self) -> None:
        b = bridge(responder({"/flatten_all": {"fills": [FILL_BODY["fill"]]}}))
        fills = await b.flatten_all()
        assert len(fills) == 1
        assert fills[0].symbol == "XAUUSD"


class TestInFlightIsNotRetried:
    async def test_a_409_in_flight_is_neither_retried_nor_a_plain_rejection(self) -> None:
        """409 in_flight means the outcome is UNKNOWN: another attempt with the
        same key is mid-send. Retrying would be exactly the double-send the key
        exists to prevent, and reporting it as a rejection would tell the desk
        nothing was placed when something may well have been."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(
                409, json={"kind": "in_flight", "detail": "being placed right now"}
            )

        with pytest.raises(BridgeOutcomeUnknownError):
            await bridge(handler).place(validated())
        assert calls["n"] == 1, "in_flight must NOT be retried"

    async def test_a_reused_key_is_not_retried_either(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(409, json={"kind": "key_reused", "detail": "different order"})

        with pytest.raises(BrokerError):
            await bridge(handler).place(validated())
        assert calls["n"] == 1


class TestRejectionsCarryTheirReason:
    async def test_the_retcode_reaches_the_caller(self) -> None:
        """A live smoke run returned HTTP 422 (rejected) and nothing else, and
        finding out it meant "market closed" needed curl. The detail is
        server-generated - a mapped retcode, not an echo of the request - so it
        is safe to surface and it is the only thing that says WHY."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                422, json={"kind": "rejected", "detail": "retcode 10018 - market closed"}
            )

        with pytest.raises(BrokerError, match="market closed"):
            await bridge(handler).place(validated())

    async def test_an_unavailable_detail_also_surfaces(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"kind": "unavailable", "detail": "no tick for XAUUSD"})

        with pytest.raises(BrokerUnavailableError, match="no tick"):
            await bridge(handler).account()
