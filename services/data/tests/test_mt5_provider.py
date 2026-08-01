"""Bars from the execution venue.

The bugs this file is about are all the same shape: a bar that looks fine and
is not. A forming candle whose close is just the last tick. A timestamp that is
naive, so it silently shifts by the host's offset. A price that went through
binary floating point on its way to the store.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from danos_data.providers import Mt5BridgeProvider, ProviderError

TOKEN = "bridge-token"  # danos:allow-secret

BAR = {
    "ts": 1_785_000_000,
    "open": 3355.10,
    "high": 3356.40,
    "low": 3354.90,
    "close": 3355.20,
    "volume": 812,
}


class TestTheTokenIsRequired:
    def test_an_empty_token_is_refused_at_construction(self) -> None:
        """The bridge answers 401 without it, so an empty token would turn
        every fetch into an auth failure reported as a data outage."""
        with pytest.raises(ProviderError, match="token"):
            Mt5BridgeProvider("http://bridge:8084", token="")

    async def test_the_token_is_sent_on_every_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("authorization", ""))
            return httpx.Response(200, json=[BAR])

        await _fetch(monkeypatch, handler)
        assert seen == [f"Bearer {TOKEN}"]


class TestParsing:
    async def test_a_bar_becomes_a_candle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        candles = await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[BAR]))
        assert len(candles) == 1
        assert candles[0].close == Decimal("3355.2")

    async def test_the_timestamp_is_aware_utc(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A naive timestamp raises when compared against an aware one - or
        worse, silently shifts every candle by the host's offset when it does
        not. The staleness check is a comparison against now()."""
        candles = await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[BAR]))
        assert candles[0].ts.tzinfo is not None
        assert candles[0].ts == datetime.fromtimestamp(BAR["ts"], tz=UTC)

    async def test_prices_do_not_go_through_binary_floating_point(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Decimal(3355.20) is Decimal('3355.19999999999981810106');
        Decimal(str(3355.20)) is Decimal('3355.20'). One of those reconciles
        against a broker statement."""
        candles = await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[BAR]))
        assert str(candles[0].close) == "3355.2"
        assert candles[0].open == Decimal("3355.10")

    async def test_a_missing_price_is_an_error_not_a_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A zero close is a price. It would be charted, forecast on, and used
        to size a position."""
        broken = {k: v for k, v in BAR.items() if k != "close"}
        with pytest.raises(ProviderError, match="missing close"):
            await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[broken]))

    async def test_a_missing_timestamp_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broken = {k: v for k, v in BAR.items() if k != "ts"}
        with pytest.raises(ProviderError, match="no ts"):
            await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[broken]))

    async def test_absent_volume_defaults_but_absent_price_does_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Volume is genuinely optional on some feeds and a missing one means
        'not reported'. A missing PRICE means the bar is unusable."""
        no_volume = {k: v for k, v in BAR.items() if k != "volume"}
        candles = await _fetch(monkeypatch, lambda r: httpx.Response(200, json=[no_volume]))
        assert candles[0].volume == Decimal(0)

    async def test_a_non_list_body_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An error object rendered as a dict must not iterate into garbage."""
        with pytest.raises(ProviderError, match="expected a list"):
            await _fetch(monkeypatch, lambda r: httpx.Response(200, json={"detail": "nope"}))


class TestFailuresAreLoud:
    async def test_an_http_error_raises_rather_than_returning_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty list is indistinguishable from a quiet market, and the
        staleness path exists to notice a dead feed."""
        with pytest.raises(ProviderError, match="mt5 bridge fetch failed"):
            await _fetch(monkeypatch, lambda r: httpx.Response(503, json={"detail": "down"}))

    async def test_a_401_is_a_fetch_failure_not_empty_data(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(ProviderError):
            await _fetch(monkeypatch, lambda r: httpx.Response(401, json={"detail": "no"}))


class TestHealthMeansItCouldServeBars:
    async def test_logged_out_is_not_healthy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A bridge whose terminal is logged out answers its port perfectly
        well and returns nothing for every symbol - which reads as a quiet
        market rather than as a broken feed."""
        body = {"connected": True, "logged_in": False, "autotrading": False}
        assert await _healthy(monkeypatch, lambda r: httpx.Response(200, json=body)) is False

    async def test_connected_and_logged_in_is_healthy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = {"connected": True, "logged_in": True, "autotrading": True}
        assert await _healthy(monkeypatch, lambda r: httpx.Response(200, json=body)) is True

    async def test_an_unreachable_bridge_is_not_healthy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        assert await _healthy(monkeypatch, boom) is False

    async def test_a_non_json_body_is_not_healthy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An HTML error page from something in front of the bridge must not
        raise out of a health check."""
        assert await _healthy(
            monkeypatch, lambda r: httpx.Response(200, text="<html>502</html>")
        ) is False


class TestTheRequest:
    async def test_the_timeframe_and_limit_are_passed_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[httpx.URL] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url)
            return httpx.Response(200, json=[BAR])

        await _fetch(monkeypatch, handler, symbol="EURUSD", timeframe="15m", limit=42)
        assert seen[0].path == "/bars/EURUSD"
        assert seen[0].params["timeframe"] == "15m"
        assert seen[0].params["limit"] == "42"


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Route the provider's own AsyncClient at a MockTransport."""
    real = httpx.AsyncClient

    def factory(*a: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


async def _fetch(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    *,
    symbol: str = "XAUUSD",
    timeframe: str = "5m",
    limit: int = 300,
) -> list[Any]:
    _install(monkeypatch, handler)
    p = Mt5BridgeProvider("http://bridge:8084", token=TOKEN)
    return await p.fetch_bars(symbol, timeframe, limit)


async def _healthy(monkeypatch: pytest.MonkeyPatch, handler: Any) -> bool:
    _install(monkeypatch, handler)
    return await Mt5BridgeProvider("http://bridge:8084", token=TOKEN).healthy()
