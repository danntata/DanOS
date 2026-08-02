"""The council's second epistemology, and how it is fetched.

Every test here is about a way the context can be WRONG WHILE LOOKING FINE -
an empty result that means "we asked the wrong endpoint", a stale headline
presented as current, an outage that reads as a quiet news day.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from danos_data.providers import NoContextSource, OpenBBContextSource

ARTICLE = {
    "date": "2026-08-02T09:00:00+00:00",
    "title": "Dollar firms after hawkish minutes",
    "source": "wire",
    "text": "The dollar index rose as minutes showed a hawkish tilt.",
}


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx.AsyncClient

    def factory(*a: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


class TestItAsksTheRightEndpoint:
    async def test_a_metal_gets_WORLD_news(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`/news/company` is an equity endpoint. XAUUSD is not a company, so
        asking it about gold returns nothing - and an empty context correctly
        disables the divergence veto, which would have made a wrong endpoint
        look like a quiet news day."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"results": [ARTICLE]})

        _install(monkeypatch, handler)
        await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert seen == ["/api/v1/news/world"]

    async def test_fx_gets_world_news_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"results": []})

        _install(monkeypatch, handler)
        await OpenBBContextSource("http://openbb:6900").context("EURUSD")
        assert seen == ["/api/v1/news/world"]

    async def test_an_UNCLASSIFIABLE_symbol_falls_back_to_world_news(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`infer_asset_class` RAISES on anything it cannot classify - correct
        on the order path, where an unclassifiable instrument must never trade.
        Here an unguarded call would turn an unfamiliar symbol into a silent
        "no context" through the caller's broad except, which is the exact
        failure this method was fixed for."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"results": [ARTICLE]})

        _install(monkeypatch, handler)
        ctx = await OpenBBContextSource("http://openbb:6900").context("AAPL")
        assert seen == ["/api/v1/news/world"]
        assert not ctx.is_empty, "an unclassifiable symbol must still get news"


class TestAnOutageIsEmptyNotFatal:
    async def test_a_500_yields_an_empty_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A news outage leaves the quantitative half untouched, so the desk
        keeps trading on bars. What it loses is the veto."""
        _install(monkeypatch, lambda r: httpx.Response(500, text="down"))
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.is_empty is True

    async def test_an_unreachable_api_yields_an_empty_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        _install(monkeypatch, boom)
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.is_empty is True

    async def test_an_html_error_page_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A proxy in front of the API returns HTML. The context path must not
        raise into the tick over it."""
        _install(monkeypatch, lambda r: httpx.Response(200, text="<html>nope</html>"))
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.is_empty is True


class TestHeadlinesCarryTheirTime:
    async def test_a_headline_without_a_timestamp_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stale news is worse than none: a council reasoning from yesterday's
        headline about today's move is confidently wrong in a way that reads as
        insight. A headline that cannot be judged for staleness is not used."""
        undated = {k: v for k, v in ARTICLE.items() if k != "date"}
        _install(monkeypatch, lambda r: httpx.Response(200, json={"results": [undated]}))
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.headlines == []

    async def test_a_headline_without_a_title_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        untitled = {k: v for k, v in ARTICLE.items() if k != "title"}
        _install(monkeypatch, lambda r: httpx.Response(200, json={"results": [untitled]}))
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.headlines == []

    async def test_a_good_headline_survives_intact(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install(monkeypatch, lambda r: httpx.Response(200, json={"results": [ARTICLE]}))
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert len(ctx.headlines) == 1
        assert ctx.headlines[0].title.startswith("Dollar firms")
        assert ctx.headlines[0].published_at.tzinfo is not None

    async def test_the_fetch_time_is_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Distinct from the headline's own timestamp: one says when it
        happened, the other when we last looked."""
        _install(monkeypatch, lambda r: httpx.Response(200, json={"results": [ARTICLE]}))
        before = datetime.now(UTC)
        ctx = await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert ctx.fetched_at >= before

    async def test_the_limit_is_respected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unbounded headline list is an unbounded prompt, and the prompt is
        what the budget is spent on."""
        many = {"results": [ARTICLE] * 50}
        _install(monkeypatch, lambda r: httpx.Response(200, json=many))
        ctx = await OpenBBContextSource("http://openbb:6900", limit=3).context("XAUUSD")
        assert len(ctx.headlines) == 3


class TestOptingOutIsExplicit:
    async def test_the_none_source_returns_an_empty_context(self) -> None:
        """"We chose to run without a data fabric" should be a configuration a
        reader can see, not the silent state the system was in for all of M3."""
        ctx = await NoContextSource().context("XAUUSD")
        assert ctx.is_empty is True
        assert ctx.source == "none"


class TestTheProviderParameterIsSent:
    """`provider` is REQUIRED by the OpenBB news API. Omitting it returns 422,
    which this class reports as "no context" - so a missing query parameter
    looked exactly like a quiet news day, right down to correctly disabling the
    divergence veto for a reason that had nothing to do with the news."""

    async def test_it_is_always_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[httpx.URL] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url)
            return httpx.Response(200, json={"results": [ARTICLE]})

        _install(monkeypatch, handler)
        await OpenBBContextSource("http://openbb:6900").context("XAUUSD")
        assert seen[0].params["provider"] == "fmp"

    async def test_it_is_configurable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every world-news provider needs a key; which one is the operator's
        choice, not ours."""
        seen: list[httpx.URL] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url)
            return httpx.Response(200, json={"results": []})

        _install(monkeypatch, handler)
        await OpenBBContextSource("http://openbb:6900", provider="tiingo").context("EURUSD")
        assert seen[0].params["provider"] == "tiingo"
