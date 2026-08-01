"""Mt5RestBridge, driven through httpx.MockTransport.

No network, no Wine, no terminal. Every test here drives a specific way the
bridge can misbehave, because the failure modes are the point: an adapter
that turns an unreachable venue into a plausible-looking answer is how a desk
trades on a broker it cannot actually see.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import httpx
import pytest
from danos_broker import AccountMismatchError, BrokerUnavailableError
from danos_broker.rest import Mt5RestBridge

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
