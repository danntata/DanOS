"""Data service: sessions, providers, backpressure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from danos_contracts import AssetClass, HealthState
from danos_data.backpressure import BackpressurePolicy, Decision
from danos_data.providers import (
    Candle,
    FakeProvider,
    MarketData,
    ProviderError,
    infer_asset_class,
)
from danos_data.sessions import NY, Session, current_session, is_market_open, seconds_until_open


def ny(y: int, m: int, d: int, h: int, minute: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=NY)


class TestSessions:
    """FX runs 24/5. Removing crypto removed the only 24/7 venue, so weekend
    handling stopped being cosmetic."""

    def test_wednesday_midday_is_open(self) -> None:
        assert is_market_open(ny(2026, 7, 15, 12))

    def test_saturday_is_closed(self) -> None:
        assert not is_market_open(ny(2026, 7, 18, 12))

    def test_friday_before_1700_is_open(self) -> None:
        assert is_market_open(ny(2026, 7, 17, 16, 59))

    def test_friday_after_1700_is_closed(self) -> None:
        assert not is_market_open(ny(2026, 7, 17, 17, 1))

    def test_sunday_before_1700_is_closed(self) -> None:
        assert not is_market_open(ny(2026, 7, 19, 16, 59))

    def test_sunday_after_1700_reopens(self) -> None:
        assert is_market_open(ny(2026, 7, 19, 17, 30))

    def test_open_check_is_timezone_correct_not_naive(self) -> None:
        """Same instant, different tz representation, same answer."""
        instant = ny(2026, 7, 18, 12)  # Saturday NY
        assert not is_market_open(instant)
        assert not is_market_open(instant.astimezone(UTC))
        assert not is_market_open(instant.astimezone(ZoneInfo("Africa/Lagos")))

    def test_sessions_follow_the_source_boundaries(self) -> None:
        # Source: Asian 17:00 -> 00:00 NY, then London, then New York.
        assert current_session(ny(2026, 7, 15, 18)) is Session.ASIAN
        assert current_session(ny(2026, 7, 15, 3)) is Session.LONDON
        assert current_session(ny(2026, 7, 15, 10)) is Session.NEW_YORK

    def test_closed_market_has_no_session(self) -> None:
        assert current_session(ny(2026, 7, 18, 12)) is Session.CLOSED

    def test_seconds_until_open_is_zero_when_open(self) -> None:
        assert seconds_until_open(ny(2026, 7, 15, 12)) == 0

    def test_weekend_sleeps_rather_than_spinning(self) -> None:
        secs = seconds_until_open(ny(2026, 7, 18, 12))  # Saturday noon
        assert secs > 0
        assert secs <= 36 * 3600, "should reopen within ~29h, not spin for days"

    def test_reopen_estimate_actually_lands_on_an_open_market(self) -> None:
        start = ny(2026, 7, 18, 12)
        reopen = start + timedelta(seconds=seconds_until_open(start))
        assert is_market_open(reopen)


class TestAssetClassification:
    def test_fx_pairs(self) -> None:
        assert infer_asset_class("EURUSD") is AssetClass.FX
        assert infer_asset_class("GBPJPY") is AssetClass.FX

    def test_metals(self) -> None:
        assert infer_asset_class("XAUUSD") is AssetClass.METAL
        assert infer_asset_class("XAGUSD") is AssetClass.METAL

    def test_indices(self) -> None:
        assert infer_asset_class("US30") is AssetClass.INDEX
        assert infer_asset_class("NAS100") is AssetClass.INDEX

    @pytest.mark.parametrize(
        "symbol",
        [
            "BTCUSDT",
            "ETHUSD",  # 6 chars ending USD - the case that broke the first version
            "SOLUSD",
            "XRPUSD",
            "ADAUSD",
            "DOGEUSDT",
            "LTCUSD",
            "BNBUSD",
        ],
    )
    def test_crypto_cannot_enter_the_pipeline(self, symbol: str) -> None:
        """Premise 6 enforced at the data layer.

        There is no crypto member on AssetClass, so a crypto instrument cannot be
        classified, and an unclassifiable instrument is refused. The absence of
        the enum member IS the enforcement.
        """
        with pytest.raises(ProviderError, match="does not trade crypto"):
            infer_asset_class(symbol)

    def test_unknown_symbol_is_refused_not_guessed(self) -> None:
        with pytest.raises(ProviderError, match="cannot classify"):
            infer_asset_class("WHATEVER123")


class TestProviderProtocol:
    def test_fake_satisfies_the_protocol(self) -> None:
        assert isinstance(FakeProvider(), MarketData)

    async def test_returns_requested_window(self) -> None:
        p = FakeProvider()
        bars = [
            Candle(
                ts=datetime(2026, 7, 1, tzinfo=UTC) + timedelta(minutes=5 * i),
                open=Decimal(100 + i),
                high=Decimal(101 + i),
                low=Decimal(99 + i),
                close=Decimal("100.5") + i,
            )
            for i in range(10)
        ]
        p.load("EURUSD", "5m", bars)
        got = await p.fetch_bars("EURUSD", "5m", limit=3)
        assert len(got) == 3
        assert got[-1] == bars[-1], "must return the most recent bars, not the oldest"

    async def test_provider_failure_is_raised_not_swallowed(self) -> None:
        """A silent data gap becomes a forecast on stale bars, which becomes a
        signal nobody can explain."""
        p = FakeProvider()
        p.fail_with = ProviderError("upstream 503")
        with pytest.raises(ProviderError, match="503"):
            await p.fetch_bars("EURUSD", "5m", limit=10)

    async def test_unknown_symbol_returns_empty_not_an_exception(self) -> None:
        assert await FakeProvider().fetch_bars("NOPE", "5m", limit=10) == []


class TestBackpressure:
    POLICY = BackpressurePolicy(warn_lag=50, max_lag=500)

    def test_no_consumers_publishes(self) -> None:
        r = self.POLICY.evaluate("market.snapshot.v1", {})
        assert r.decision is Decision.PUBLISH
        assert r.health is HealthState.OK

    def test_healthy_lag_publishes(self) -> None:
        r = self.POLICY.evaluate("s", {"forecast": 5, "console": 2})
        assert r.decision is Decision.PUBLISH
        assert r.should_publish

    def test_warn_lag_publishes_but_flags_degraded(self) -> None:
        r = self.POLICY.evaluate("s", {"forecast": 60})
        assert r.decision is Decision.PUBLISH_DEGRADED
        assert r.should_publish
        assert r.health is HealthState.DEGRADED

    def test_max_lag_sheds_the_cycle(self) -> None:
        r = self.POLICY.evaluate("s", {"council": 900})
        assert r.decision is Decision.SKIP
        assert not r.should_publish
        assert r.worst_group == "council"

    def test_judges_the_worst_consumer_not_the_average(self) -> None:
        """A healthy fast consumer must not mask a stalled slow one - which is
        exactly the case this exists to catch."""
        r = self.POLICY.evaluate("s", {"forecast": 0, "console": 0, "council": 800})
        assert r.decision is Decision.SKIP
        assert r.worst_group == "council"
        assert r.max_lag == 800

    def test_boundaries_are_inclusive(self) -> None:
        assert self.POLICY.evaluate("s", {"g": 49}).decision is Decision.PUBLISH
        assert self.POLICY.evaluate("s", {"g": 50}).decision is Decision.PUBLISH_DEGRADED
        assert self.POLICY.evaluate("s", {"g": 499}).decision is Decision.PUBLISH_DEGRADED
        assert self.POLICY.evaluate("s", {"g": 500}).decision is Decision.SKIP

    def test_unknowable_lag_is_treated_as_maximally_behind(self) -> None:
        """'I cannot tell' and 'fine' are not the same answer when the
        alternative is filling a noeviction bus."""
        r = self.POLICY.evaluate("s", {"stale_group": 10**9})
        assert r.decision is Decision.SKIP

    def test_rejects_incoherent_policy(self) -> None:
        with pytest.raises(ValueError, match="warn_lag"):
            BackpressurePolicy(warn_lag=500, max_lag=50)
