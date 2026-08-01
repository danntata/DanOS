"""The server that runs inside Wine, against FakeMt5.

Runs in CI with no terminal, no Wine and no network - which is the point of
having the MetaTrader calls behind one narrow surface.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated

sys.path.insert(0, str(Path(__file__).parents[1] / "mt5-bridge"))

from bridge_server import create_bridge_app  # noqa: E402
from broker_fakes import FakeMt5  # noqa: E402

TOKEN = "server-side-token-not-real"  # danos:allow-secret


def client(mt5: FakeMt5) -> httpx.AsyncClient:
    app = create_bridge_app(mt5, token=TOKEN, broker_label="mt5:TestBroker")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge")


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _order_json() -> dict[str, Any]:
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
        checks_passed=["symbol"],
    ).model_dump(mode="json")


class TestAuth:
    async def test_no_token_is_refused(self) -> None:
        async with client(FakeMt5()) as c:
            assert (await c.get("/health")).status_code == 401

    async def test_a_wrong_token_is_refused(self) -> None:
        async with client(FakeMt5()) as c:
            resp = await c.get("/health", headers={"Authorization": "Bearer wrong"})
            assert resp.status_code == 401

    async def test_the_token_is_never_echoed(self) -> None:
        """An error body that quotes the supplied token puts it in the
        caller's logs, which is where tokens go to be leaked."""
        async with client(FakeMt5()) as c:
            resp = await c.get("/health", headers={"Authorization": "Bearer wrong"})
            assert TOKEN not in resp.text
            assert "wrong" not in resp.text


class TestHealth:
    async def test_it_reports_autotrading_separately(self) -> None:
        """Connected, logged in and able-to-trade are three different facts,
        and only the third decides whether an order will be accepted."""
        mt5 = FakeMt5()
        mt5.trade_allowed = False
        async with client(mt5) as c:
            body = (await c.get("/health", headers=auth())).json()
        assert body["connected"] is True
        assert body["autotrading"] is False


class TestPlaceIsIdempotent:
    async def test_a_repeated_key_does_not_reach_the_terminal_twice(self) -> None:
        """Asserted on the MT5 CALL COUNT, not the response. An identical
        response is exactly what a double-send would also produce."""
        mt5 = FakeMt5()
        body = {"order": _order_json(), "idempotency_key": "abcdefgh1234"}

        async with client(mt5) as c:
            first = await c.post("/place", json=body, headers=auth())
            second = await c.post("/place", json=body, headers=auth())

        assert first.status_code == 200
        assert second.status_code == 200
        assert mt5.order_send_calls == 1, "the second call MUST NOT have placed"
        assert second.json()["replayed"] is True
        assert first.json()["fill"] == second.json()["fill"]

    async def test_a_different_key_does_place_again(self) -> None:
        mt5 = FakeMt5()
        async with client(mt5) as c:
            await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "key-one-1234"},
                headers=auth(),
            )
            await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "key-two-1234"},
                headers=auth(),
            )
        assert mt5.order_send_calls == 2

    async def test_a_missing_key_is_refused(self) -> None:
        mt5 = FakeMt5()
        async with client(mt5) as c:
            resp = await c.post("/place", json={"order": _order_json()}, headers=auth())
        assert resp.status_code == 400
        assert mt5.order_send_calls == 0


class TestRejectionsAreDistinctFromOutages:
    async def test_a_bad_retcode_is_rejected_not_unavailable(self) -> None:
        """10027 is AutoTrading disabled - a decision the terminal made. The
        client must not retry it."""
        mt5 = FakeMt5()
        mt5.next_retcode = 10027
        async with client(mt5) as c:
            resp = await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "reject-key-1"},
                headers=auth(),
            )
        assert resp.status_code == 422
        assert resp.json()["kind"] == "rejected"
        assert "10027" in resp.json()["detail"]

    async def test_a_rejected_order_is_not_recorded_as_filled(self) -> None:
        """A rejection must not populate the idempotency map, or a legitimate
        retry would be answered with a fill that never happened."""
        mt5 = FakeMt5()
        mt5.next_retcode = 10027
        body = {"order": _order_json(), "idempotency_key": "reject-key-2"}
        async with client(mt5) as c:
            await c.post("/place", json=body, headers=auth())
            mt5.next_retcode = 10009
            ok = await c.post("/place", json=body, headers=auth())
        assert ok.status_code == 200
        assert ok.json()["replayed"] is False

    async def test_no_tick_is_unavailable(self) -> None:
        mt5 = FakeMt5()
        mt5.tick_available = False
        async with client(mt5) as c:
            resp = await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "no-tick-key"},
                headers=auth(),
            )
        assert resp.status_code == 503
        assert resp.json()["kind"] == "unavailable"


class TestTick:
    async def test_it_returns_bid_and_ask(self) -> None:
        async with client(FakeMt5()) as c:
            body = (await c.get("/tick/XAUUSD", headers=auth())).json()
        assert body["ask"] > body["bid"]


class TestConcurrentPlaceCannotDoubleSend:
    """Found by security review, with a working probe.

    The original check-then-act had `if key in fills` and `fills[key] = ...`
    separated by the blocking order_send. `place` is a sync def, so FastAPI
    runs it in the threadpool - genuinely concurrent. Two same-key requests
    both placed, both returned replayed=False, and the desk recorded one fill
    while holding two positions.

    This is reachable through the CLIENT'S OWN RETRY, not just a hostile
    caller: a venue slower than the 30s client timeout produces a retry with
    the same key while the first request is still inside order_send. The key
    only helped after the first call returned, which is exactly when it was no
    longer needed.
    """

    async def test_two_concurrent_calls_place_once(self) -> None:
        import asyncio

        mt5 = SlowFakeMt5(delay_seconds=0.3)
        body = {"order": _order_json(), "idempotency_key": "concurrent-1234"}

        async with client(mt5) as c:
            first, second = await asyncio.gather(
                c.post("/place", json=body, headers=auth()),
                c.post("/place", json=body, headers=auth()),
                return_exceptions=False,
            )

        assert mt5.order_send_calls == 1, (
            f"THE RACE: {mt5.order_send_calls} orders placed for one intent"
        )
        statuses = sorted([first.status_code, second.status_code])
        # One wins with a fill; the other is told the outcome is UNKNOWN rather
        # than being handed a fill it did not cause or a false "not placed".
        assert statuses == [200, 409], statuses

    async def test_the_loser_is_told_the_outcome_is_unknown(self) -> None:
        import asyncio

        mt5 = SlowFakeMt5(delay_seconds=0.3)
        body = {"order": _order_json(), "idempotency_key": "concurrent-5678"}

        async with client(mt5) as c:
            results = await asyncio.gather(
                c.post("/place", json=body, headers=auth()),
                c.post("/place", json=body, headers=auth()),
            )

        conflict = next(r for r in results if r.status_code == 409)
        assert conflict.json()["kind"] == "in_flight"


class TestKeyIsBoundToItsOrder:
    async def test_reusing_a_key_for_a_different_order_is_refused(self) -> None:
        """A replay returns a recorded fill. If the key is not bound to the
        order it was issued for, a key reused for a different symbol gets a
        success for an order that was never sent - and the desk records it."""
        mt5 = FakeMt5()
        first = {"order": _order_json(), "idempotency_key": "bound-key-1234"}
        other = _order_json()
        other["intent"]["symbol"] = "EURUSD"
        second = {"order": other, "idempotency_key": "bound-key-1234"}

        async with client(mt5) as c:
            assert (await c.post("/place", json=first, headers=auth())).status_code == 200
            clash = await c.post("/place", json=second, headers=auth())

        assert clash.status_code == 409
        assert mt5.order_send_calls == 1


class TestTheDocsAreNotPublic:
    async def test_openapi_is_not_served(self) -> None:
        """An unauthenticated scanner should not be handed the full
        order-placing surface."""
        async with client(FakeMt5()) as c:
            for path in ("/openapi.json", "/docs", "/redoc"):
                assert (await c.get(path)).status_code == 404, path


class TestMalformedAuthDoesNotCrash:
    async def test_a_non_ascii_bearer_is_401_not_500(self) -> None:
        """HTTP headers are latin-1 decoded, so one high byte produced a str
        compare_digest refuses, raising TypeError - a 500 with a full traceback
        per request, unauthenticated and infinitely repeatable. On the DanOS
        side a 500 maps to BrokerUnavailableError, so an unauthenticated caller
        could push the desk toward demotion."""
        # Raw BYTES: httpx refuses to ascii-encode a non-ASCII header value, but
        # a socket-level client sends the byte happily and the server decodes it
        # latin-1. That is the path that produced the 500.
        async with client(FakeMt5()) as c:
            resp = await c.get("/health", headers={b"Authorization": b"Bearer \xe9\xe9\xe9"})
        assert resp.status_code == 401


class TestKeyLengthIsBounded:
    async def test_an_enormous_key_is_refused(self) -> None:
        """The floor was 8 with no ceiling, and entries live 24 hours."""
        async with client(FakeMt5()) as c:
            resp = await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "x" * 200_000},
                headers=auth(),
            )
        assert resp.status_code == 400


class SlowFakeMt5(FakeMt5):
    """order_send that blocks, so the race window is real and reproducible."""

    def __init__(self, *, delay_seconds: float) -> None:
        super().__init__()
        self._delay = delay_seconds
        self._ticket = 1000

    def order_send(self, request: dict[str, Any]) -> Any:
        import time as _time

        self.order_send_calls += 1
        self.sent.append(request)
        _time.sleep(self._delay)
        self._ticket += 1
        from broker_fakes import FakeObj

        return FakeObj(
            retcode=self.next_retcode,
            price=request.get("price", 3350.5),
            volume=request.get("volume", 0.1),
            order=self._ticket,
        )


class TestBars:
    """Candles from the venue we execute on."""

    async def test_the_forming_bar_is_excluded(self) -> None:
        """copy_rates_from_pos(.., 0, n) includes the candle currently being
        built: its close is just the last tick, and its high and low will still
        move. A forecast fitted on it is fitted partly on a bar that has not
        happened, and it changes underneath you between one tick and the next.

        The assertion is on the CALL, not the response - a response with the
        right NUMBER of bars is exactly what an off-by-one would also produce.
        """
        mt5 = FakeMt5()
        async with client(mt5) as c:
            await c.get("/bars/XAUUSD?timeframe=5m&limit=5", headers=auth())
        _, _, start, count = mt5.rates_calls[0]
        assert start == 1, "start=0 hands back the forming bar"
        assert count == 5

    async def test_the_timeframe_maps_to_metatraders_encoding(self) -> None:
        """M5 is 5 but H1 is 16385. A map that looked plausible and was wrong
        would silently forecast on the wrong resolution."""
        mt5 = FakeMt5()
        async with client(mt5) as c:
            await c.get("/bars/XAUUSD?timeframe=1h", headers=auth())
        assert mt5.rates_calls[0][1] == 16385

    async def test_an_unknown_timeframe_is_refused(self) -> None:
        """NOT silently defaulted to 5m. A typo that quietly changes the
        resolution is a strategy running on data it was not designed for."""
        async with client(FakeMt5()) as c:
            resp = await c.get("/bars/XAUUSD?timeframe=7m", headers=auth())
        assert resp.status_code == 400
        assert "unknown timeframe" in resp.json()["detail"]

    async def test_an_unbounded_limit_is_refused(self) -> None:
        """A decade of M1 stalls the single-threaded bridge for every caller,
        including the one trying to flatten."""
        async with client(FakeMt5()) as c:
            assert (await c.get("/bars/XAUUSD?limit=999999", headers=auth())).status_code == 400
            assert (await c.get("/bars/XAUUSD?limit=0", headers=auth())).status_code == 400

    async def test_no_bars_is_an_error_not_an_empty_list(self) -> None:
        """An empty list reads as a quiet market. A symbol missing from Market
        Watch is not a quiet market, and the message says where to look."""
        mt5 = FakeMt5()
        mt5.bars_available = False
        async with client(mt5) as c:
            resp = await c.get("/bars/XAUUSD", headers=auth())
        assert resp.status_code == 503
        assert "Market Watch" in resp.json()["detail"]

    async def test_bars_need_the_token(self) -> None:
        async with client(FakeMt5()) as c:
            assert (await c.get("/bars/XAUUSD")).status_code == 401

    async def test_the_payload_carries_ohlcv_and_an_epoch_ts(self) -> None:
        async with client(FakeMt5()) as c:
            rows = (await c.get("/bars/XAUUSD?limit=3", headers=auth())).json()
        assert len(rows) == 3
        assert set(rows[0]) == {"ts", "open", "high", "low", "close", "volume"}
        assert isinstance(rows[0]["ts"], int)
