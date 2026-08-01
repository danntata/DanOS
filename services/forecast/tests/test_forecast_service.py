"""The forecast loop.

The theme, as everywhere else in DanOS: a forecast that could not be computed
must surface as STALENESS, never as a neutral number. A fabricated forecast
gets sized and traded exactly like a real one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_data.ports import FakeBus, FakeStore
from danos_data.providers import Candle
from danos_forecast import FakeForecaster, ForecastError, ForecastService, ForecastSpec
from danos_forecast.service import FORECAST_STREAM, HEALTH_STREAM, STALE_STREAM

T0 = datetime(2026, 7, 15, tzinfo=UTC)


def candles(n: int = 60) -> list[Candle]:
    px, d = Decimal("3350"), Decimal("0.5")
    return [
        Candle(
            ts=T0 + timedelta(minutes=5 * i),
            open=px + d * i,
            high=px + d * i + 3,
            low=px + d * i - 3,
            close=px + d * i,
            volume=Decimal(100),
        )
        for i in range(n)
    ]


class BrokenForecaster:
    name = "broken"

    def __init__(self, message: str = "model unavailable") -> None:
        self._message = message

    async def ready(self) -> bool:
        return False

    async def forecast(
        self, symbol: str, candles: list[Candle], *, horizon_bars: int, sample_count: int
    ) -> object:
        raise ForecastError(f"{symbol}: {self._message}")


class FlakyForecaster:
    """Fails on the given call numbers (1-indexed), succeeds otherwise.

    Lets a test drive a recover-then-fail sequence without reaching into the
    service's private state to swap the forecaster mid-run.
    """

    name = "flaky"

    def __init__(self, *, fail_on: set[int]) -> None:
        self._fail_on = fail_on
        self._calls = 0
        self._good = FakeForecaster(drift=0.004, spread=0.001)

    async def ready(self) -> bool:
        return True

    async def forecast(
        self, symbol: str, candles: list[Candle], *, horizon_bars: int, sample_count: int
    ) -> object:
        self._calls += 1
        if self._calls in self._fail_on:
            msg = f"{symbol}: scheduled failure on call {self._calls}"
            raise ForecastError(msg)
        return await self._good.forecast(
            symbol, candles, horizon_bars=horizon_bars, sample_count=sample_count
        )


def service(*, forecaster: object | None = None) -> tuple[ForecastService, FakeStore, FakeBus]:
    store, bus = FakeStore(), FakeBus()
    store.seed("snap-1", candles())
    svc = ForecastService(
        forecaster=forecaster or FakeForecaster(drift=0.004, spread=0.001),  # type: ignore[arg-type]
        store=store,
        bus=bus,
    )
    return svc, store, bus


def published(bus: FakeBus, stream: str) -> list[object]:
    return [e.payload for s, e in bus.published if s == stream]


class TestHappyPath:
    async def test_a_snapshot_becomes_a_published_forecast(self) -> None:
        svc, _, bus = service()
        result = await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])

        assert result.published == 1
        assert not result.stale
        events = published(bus, FORECAST_STREAM)
        assert len(events) == 1
        assert events[0].symbol == "XAUUSD"  # type: ignore[attr-defined]

    async def test_the_event_points_back_at_its_snapshot(self) -> None:
        """The bus carries a POINTER. Without the id the forecast cannot be
        reproduced or audited against the bars it was computed from."""
        svc, _, bus = service()
        await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])
        assert published(bus, FORECAST_STREAM)[0].snapshot_id == "snap-1"  # type: ignore[attr-defined]

    async def test_the_paths_themselves_do_not_travel(self) -> None:
        """30 paths x 12 bars is 360 floats per symbol per cycle. The bus
        carries the reduction; anything needing paths recomputes from the id."""
        svc, _, bus = service()
        await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])
        payload = published(bus, FORECAST_STREAM)[0]
        assert not hasattr(payload, "paths")
        assert payload.dispersion >= 0.0  # type: ignore[attr-defined]

    async def test_health_is_emitted_every_cycle(self) -> None:
        svc, _, bus = service()
        await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])
        assert len(published(bus, HEALTH_STREAM)) == 1


class TestAMissingForecastIsStaleNotNeutral:
    async def test_a_model_failure_publishes_stale_and_no_forecast(self) -> None:
        svc, _, bus = service(forecaster=BrokenForecaster())
        result = await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])

        assert result.published == 0
        assert result.stale == ["XAUUSD"]
        assert published(bus, FORECAST_STREAM) == [], "no forecast may be invented"
        assert len(published(bus, STALE_STREAM)) == 1

    async def test_an_unreadable_snapshot_does_not_forecast(self) -> None:
        """Forecasting from bars we could not load would produce a confident
        number about nothing."""
        svc, store, bus = service()
        store.read_fail_with = RuntimeError("connection reset")

        result = await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])
        assert result.stale == ["XAUUSD"]
        assert published(bus, FORECAST_STREAM) == []

    async def test_an_empty_snapshot_is_stale_not_a_forecast_of_nothing(self) -> None:
        svc, _, bus = service()
        result = await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="does-not-exist")])
        assert result.stale == ["XAUUSD"]
        assert published(bus, FORECAST_STREAM) == []

    async def test_three_consecutive_failures_is_the_demotion_trigger(self) -> None:
        """Three in a row is FORECAST_STALENESS, which changes execution mode.
        The count must accumulate ACROSS cycles, not reset each time."""
        svc, _, bus = service(forecaster=BrokenForecaster())
        spec = ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")

        for _ in range(3):
            await svc.run_cycle([spec])

        counts = [e.consecutive_failures for e in published(bus, STALE_STREAM)]  # type: ignore[attr-defined]
        assert counts == [1, 2, 3]

    async def test_a_success_resets_the_streak(self) -> None:
        """Two failures then a success then a failure is NOT three in a row.
        Treating it as one would demote a desk that had already recovered."""
        store, bus = FakeStore(), FakeBus()
        store.seed("snap-1", candles())

        flaky = FlakyForecaster(fail_on={1, 2, 4})
        svc = ForecastService(forecaster=flaky, store=store, bus=bus)  # type: ignore[arg-type]
        spec = ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")

        for _ in range(4):
            await svc.run_cycle([spec])

        counts = [e.consecutive_failures for e in published(bus, STALE_STREAM)]  # type: ignore[attr-defined]
        assert counts == [1, 2, 1], "the streak must reset on success"


class TestPartialCyclesAreVisible:
    async def test_one_bad_symbol_does_not_stop_the_others(self) -> None:
        svc, store, bus = service()
        store.seed("snap-2", candles())

        result = await svc.run_cycle(
            [
                ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1"),
                ForecastSpec(symbol="EURUSD", snapshot_id="missing"),
                ForecastSpec(symbol="GBPUSD", snapshot_id="snap-2"),
            ]
        )
        assert result.published == 2
        assert result.stale == ["EURUSD"]

    async def test_a_partial_cycle_reports_degraded(self) -> None:
        """A cycle that forecast 2 of 3 must not look identical to a quiet
        market."""
        svc, store, _ = service()
        store.seed("snap-2", candles())
        result = await svc.run_cycle(
            [
                ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1"),
                ForecastSpec(symbol="EURUSD", snapshot_id="missing"),
            ]
        )
        assert result.health.value != "ok"


class TestSpecValidation:
    def test_a_single_sample_is_not_a_distribution(self) -> None:
        """sample_count=1 gives dispersion 0.0 and direction probability
        exactly 1.0 or 0.0 - a point estimate every consumer would size as
        certainty."""
        with pytest.raises(ValueError, match="at least 2"):
            ForecastSpec(symbol="XAUUSD", snapshot_id="s", sample_count=1)

    def test_a_zero_horizon_is_refused(self) -> None:
        with pytest.raises(ValueError, match="horizon_bars"):
            ForecastSpec(symbol="XAUUSD", snapshot_id="s", horizon_bars=0)


class TestTheTraceIsInherited:
    """The forecast used to mint its own trace id, so a forecast and the
    snapshot it was computed FROM could never be joined. Nothing failed: both
    events were written and both ids were valid. `danos trace` simply returned
    one event and stopped."""

    async def test_the_callers_trace_is_used(self) -> None:
        svc, _, bus = service()
        await svc.run_cycle(
            [ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1", trace_id="trace-from-bars")]
        )
        traces = [e.trace_id for s, e in bus.published if s == FORECAST_STREAM]
        assert traces == ["trace-from-bars"]

    async def test_a_stale_event_carries_it_too(self) -> None:
        """The failure path is the one an operator traces. A staleness event
        on a fresh id is unreachable from the snapshot that caused it."""
        svc, _, bus = service()
        await svc.run_cycle(
            [ForecastSpec(symbol="XAUUSD", snapshot_id="missing", trace_id="trace-from-bars")]
        )
        traces = [e.trace_id for s, e in bus.published if s == STALE_STREAM]
        assert traces == ["trace-from-bars"]

    async def test_no_trace_supplied_still_mints_one(self) -> None:
        """A direct curl or a backfill has no upstream. That is genuinely a new
        chain, and it must still be traceable rather than empty."""
        svc, _, bus = service()
        await svc.run_cycle([ForecastSpec(symbol="XAUUSD", snapshot_id="snap-1")])
        traces = [e.trace_id for s, e in bus.published if s == FORECAST_STREAM]
        assert len(traces) == 1
        assert traces[0]
