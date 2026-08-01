"""The fetch loop. Where session, backpressure, provider failure and partial
writes all meet, so every branch gets an explicit test."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_contracts import HealthState
from danos_data.backpressure import BackpressurePolicy
from danos_data.ports import FakeBus, FakeStore, SnapshotBus, SnapshotStore
from danos_data.providers import Candle, FakeProvider, ProviderError
from danos_data.service import (
    SNAPSHOT_STREAM,
    STALE_STREAM,
    DataService,
    SymbolSpec,
)
from danos_data.sessions import NY

OPEN = datetime(2026, 7, 15, 12, tzinfo=NY)  # Wednesday midday
CLOSED = datetime(2026, 7, 18, 12, tzinfo=NY)  # Saturday midday


def candles(n: int = 5) -> list[Candle]:
    base = datetime(2026, 7, 15, tzinfo=UTC)
    return [
        Candle(
            ts=base + timedelta(minutes=5 * i),
            open=Decimal(3350 + i),
            high=Decimal(3355 + i),
            low=Decimal(3345 + i),
            close=Decimal(3352 + i),
        )
        for i in range(n)
    ]


def build(
    *,
    universe: list[SymbolSpec] | None = None,
    policy: BackpressurePolicy | None = None,
    respect_sessions: bool = True,
) -> tuple[DataService, FakeProvider, FakeStore, FakeBus]:
    provider, store, bus = FakeProvider(), FakeStore(), FakeBus()
    specs = universe or [SymbolSpec(symbol="XAUUSD", timeframe="5m", venue="ICMarketsSC-Demo")]
    for s in specs:
        provider.load(s.symbol, s.timeframe, candles())
    svc = DataService(
        provider=provider,
        store=store,
        bus=bus,
        universe=specs,
        policy=policy,
        respect_sessions=respect_sessions,
    )
    return svc, provider, store, bus


class TestPortsAreSatisfied:
    def test_fakes_implement_the_protocols(self) -> None:
        assert isinstance(FakeStore(), SnapshotStore)
        assert isinstance(FakeBus(), SnapshotBus)


class TestHappyPath:
    async def test_writes_then_publishes(self) -> None:
        svc, _, store, bus = build()
        result = await svc.run_cycle(OPEN)

        assert result.published == 1
        assert len(store.writes) == 1
        snapshots = [e for s, e in bus.published if s == SNAPSHOT_STREAM]
        assert len(snapshots) == 1

    async def test_publishes_a_POINTER_not_the_bars(self) -> None:
        """The bus carries an id and scalars. 500-bar windows on Redis is how a
        200MB budget becomes 3GB."""
        svc, _, _, bus = build()
        await svc.run_cycle(OPEN)

        payload = next(e for s, e in bus.published if s == SNAPSHOT_STREAM).payload
        dumped = payload.model_dump()
        assert "snapshot_id" in dumped
        assert dumped["bar_count"] == 5
        assert not any(isinstance(v, list) for v in dumped.values()), (
            "no bar array may travel on the bus"
        )

    async def test_snapshot_carries_the_classified_asset_class(self) -> None:
        svc, _, _, bus = build()
        await svc.run_cycle(OPEN)
        payload = next(e for s, e in bus.published if s == SNAPSHOT_STREAM).payload
        assert payload.asset_class.value == "metal"  # XAUUSD

    async def test_each_symbol_gets_its_own_trace(self) -> None:
        specs = [
            SymbolSpec(symbol="XAUUSD", timeframe="5m", venue="v"),
            SymbolSpec(symbol="EURUSD", timeframe="5m", venue="v"),
        ]
        svc, _, _, bus = build(universe=specs)
        await svc.run_cycle(OPEN)
        traces = {e.trace_id for s, e in bus.published if s == SNAPSHOT_STREAM}
        assert len(traces) == 2, "each symbol starts its own decision chain"


class TestMarketClosed:
    async def test_closed_market_fetches_nothing(self) -> None:
        svc, provider, store, bus = build()
        result = await svc.run_cycle(CLOSED)

        assert result.market_closed
        assert provider.calls == [], "must not hit the provider at the weekend"
        assert store.writes == []
        assert bus.published == []

    async def test_closed_market_is_not_a_fault(self) -> None:
        svc, _, _, _ = build()
        result = await svc.run_cycle(CLOSED)
        assert result.health is HealthState.OK


class TestBackpressure:
    async def test_sheds_the_cycle_when_a_consumer_stalls(self) -> None:
        svc, provider, store, bus = build(policy=BackpressurePolicy(warn_lag=10, max_lag=100))
        bus.set_lag(SNAPSHOT_STREAM, "council", 500)

        result = await svc.run_cycle(OPEN)

        assert result.shed
        assert result.published == 0
        assert provider.calls == [], "shedding must happen BEFORE spending a fetch"
        assert store.writes == []

    async def test_shedding_still_reports_health(self) -> None:
        svc, _, _, bus = build(policy=BackpressurePolicy(warn_lag=10, max_lag=100))
        bus.set_lag(SNAPSHOT_STREAM, "council", 500)
        result = await svc.run_cycle(OPEN)

        assert result.health is HealthState.DEGRADED
        health = [e for s, e in bus.published if s == "system.health.v1"]
        assert health, "a shed cycle must still say so out loud"
        assert health[-1].payload.consumer_lag == 500

    async def test_warn_level_lag_still_publishes(self) -> None:
        svc, _, _, bus = build(policy=BackpressurePolicy(warn_lag=10, max_lag=100))
        bus.set_lag(SNAPSHOT_STREAM, "council", 50)
        result = await svc.run_cycle(OPEN)
        assert not result.shed
        assert result.published == 1


class TestProviderFailure:
    async def test_provider_error_emits_stale_not_a_crash(self) -> None:
        svc, provider, _, bus = build()
        provider.fail_with = ProviderError("upstream 503")

        result = await svc.run_cycle(OPEN)

        assert result.stale == 1
        assert result.published == 0
        stale = [e for s, e in bus.published if s == STALE_STREAM]
        assert len(stale) == 1
        assert "503" in stale[0].payload.reason

    async def test_empty_response_counts_as_stale(self) -> None:
        svc, provider, _, _ = build()
        provider.load("XAUUSD", "5m", [])
        result = await svc.run_cycle(OPEN)
        assert result.stale == 1

    async def test_consecutive_failures_accumulate_to_the_threshold(self) -> None:
        svc, provider, _, _ = build()
        provider.fail_with = ProviderError("down")

        for expected in (1, 2, 3):
            await svc.run_cycle(OPEN)
            assert svc.consecutive_failures("XAUUSD") == expected

    async def test_a_good_fetch_resets_the_counter(self) -> None:
        svc, provider, _, _ = build()
        provider.fail_with = ProviderError("down")
        await svc.run_cycle(OPEN)
        assert svc.consecutive_failures("XAUUSD") == 1

        provider.fail_with = None
        await svc.run_cycle(OPEN)
        assert svc.consecutive_failures("XAUUSD") == 0

    async def test_one_bad_symbol_does_not_stop_the_others(self) -> None:
        specs = [
            SymbolSpec(symbol="XAUUSD", timeframe="5m", venue="v"),
            SymbolSpec(symbol="EURUSD", timeframe="5m", venue="v"),
        ]
        svc, provider, _, _ = build(universe=specs)
        provider.load("XAUUSD", "5m", [])  # this one is stale

        result = await svc.run_cycle(OPEN)
        assert result.stale == 1
        assert result.published == 1, "EURUSD must still publish"


class TestWriteBeforePublish:
    async def test_a_failed_write_does_NOT_publish(self) -> None:
        """A pointer to bars that were never stored would surface the failure
        three services downstream instead of here."""
        svc, _, store, bus = build()
        store.fail_with = RuntimeError("disk full")

        result = await svc.run_cycle(OPEN)

        assert result.published == 0
        assert [e for s, e in bus.published if s == SNAPSHOT_STREAM] == []
        assert any("store write failed" in e for e in result.errors)

    async def test_write_failure_is_reported_not_swallowed(self) -> None:
        svc, _, store, _ = build()
        store.fail_with = RuntimeError("disk full")
        result = await svc.run_cycle(OPEN)
        assert result.errors


class TestCryptoRefusal:
    @pytest.mark.parametrize("symbol", ["ETHUSD", "BTCUSD", "SOLUSD"])
    async def test_crypto_symbol_never_reaches_the_provider(self, symbol: str) -> None:
        """Refused at classification, before a fetch is even attempted."""
        specs = [SymbolSpec(symbol=symbol, timeframe="5m", venue="v")]
        svc, provider, store, bus = build(universe=specs)

        result = await svc.run_cycle(OPEN)

        assert provider.calls == [], "must not even fetch a crypto instrument"
        assert store.writes == []
        assert result.published == 0
        assert any("does not trade crypto" in e for e in result.errors)


# 2026-08-01 is a Saturday: FX is shut.
SATURDAY = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


class TestTheSessionCheckCanBeTurnedOff:
    """TWO independent session checks guard the tick: the scheduler's and this
    one. Defence in depth on a normal day - and on a Saturday it means turning
    off the scheduler's alone produces a cycle abandoned one layer down, which
    reads as the flag not working rather than as a second check doing its job.
    """

    async def test_a_closed_market_is_refused_by_default(self) -> None:
        svc, *_ = build()
        result = await svc.run_cycle(now=SATURDAY)
        assert result.market_closed is True
        assert not result.snapshots

    async def test_the_override_runs_the_cycle_anyway(self) -> None:
        """So the whole pipeline can be dry-run on a weekend, when a mistake
        costs nothing, rather than first exercised at the Sunday open."""
        svc, *_ = build(respect_sessions=False)
        result = await svc.run_cycle(now=SATURDAY)
        assert result.market_closed is False
        assert result.snapshots

    def test_the_default_is_ON_so_forgetting_it_is_safe(self) -> None:
        """The dangerous direction is the one that has to be said out loud."""
        import inspect

        assert inspect.signature(DataService.__init__).parameters[
            "respect_sessions"
        ].default is True
