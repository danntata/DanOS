"""The tick, and the clock that drives it.

The property under test throughout: A TICK THAT COULD NOT DO ITS WORK MUST NOT
LOOK LIKE A TICK THAT FOUND NOTHING TO DO. Those two produce identical numbers
(0 trades) and mean opposite things.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from danos_broker import ReplayBroker, ReplayCosts
from danos_contracts import (
    AssetClass,
    ConsensusOutcome,
    ExecutionMode,
    Mandate,
    SymbolRule,
)
from danos_contracts.events import (
    ConsensusScore,
    DebateVerdict,
    KronosForecast,
    MarketContext,
    MarketSnapshot,
    NewsItem,
)
from danos_data.ports import FakeBus, FakeStore
from danos_data.providers import Candle, FakeProvider
from danos_data.service import DataService, SymbolSpec
from danos_decision import FakeCouncil, ModelPricing, RankingPolicy, TokenGovernor
from danos_desk import (
    DemotionThresholds,
    DeskBelief,
    DeskRuntime,
    DeskService,
    ModeWAL,
    ReconciliationGate,
    reconcile,
)
from danos_runner import (
    ForecastUnavailable,
    Pipeline,
    PipelineConfig,
    Scheduler,
    TickResult,
)

# A Wednesday during the London/NY overlap: unambiguously open.
OPEN = datetime(2026, 7, 15, 14, 0, tzinfo=UTC)
MAX_DISPERSION = 0.10


def tape(n: int = 60) -> list[Candle]:
    px, d = Decimal("3350"), Decimal("0.5")
    return [
        Candle(
            ts=OPEN - timedelta(minutes=5 * (n - i)),
            open=px + d * i,
            high=px + d * i + 3,
            low=px + d * i - 3,
            close=px + d * i,
            volume=Decimal(100),
        )
        for i in range(n)
    ]


def forecast_for(symbol: str, snapshot_id: str, *, prob_up: float = 0.90) -> KronosForecast:
    return KronosForecast(
        snapshot_id=snapshot_id,
        symbol=symbol,
        model="kronos-mini",
        horizon_bars=12,
        sample_count=30,
        p10=Decimal(3340),
        p50=Decimal(3355),
        p90=Decimal(3370),
        low_p05=Decimal(3335),
        high_p95=Decimal(3375),
        direction_prob_up=prob_up,
        expected_move_pct=1.0,
        dispersion=0.02,
        edge_score=abs(prob_up - 0.5) * 2,
        latency_ms=300,
    )


class StubForecastClient:
    """Answers for every symbol unless told to fail."""

    def __init__(self, *, fail_symbols: set[str] | None = None, fail_all: bool = False) -> None:
        self.fail_symbols = fail_symbols or set()
        self.fail_all = fail_all
        self.calls: list[str] = []
        # What trace the pipeline handed us, per symbol. Recorded so a test can
        # assert the chain is joined rather than merely that a call happened.
        self.traces: dict[str, str] = {}

    async def forecast(
        self,
        *,
        snapshot_id: str,
        symbol: str,
        timeframe: str,
        horizon_bars: int,
        sample_count: int,
        trace_id: str,
    ) -> KronosForecast:
        self.calls.append(symbol)
        self.traces[symbol] = trace_id
        if self.fail_all or symbol in self.fail_symbols:
            msg = f"{symbol}: forecast service returned HTTP 503"
            raise ForecastUnavailable(msg)
        return forecast_for(symbol, snapshot_id)


def mandate() -> Mandate:
    return Mandate(
        version=1,
        expires_at=datetime.now(UTC) + timedelta(days=30),
        symbols=[
            SymbolRule(symbol="XAUUSD", asset_class=AssetClass.METAL, max_volume=Decimal("0.50")),
            SymbolRule(symbol="EURUSD", asset_class=AssetClass.FX, max_volume=Decimal("0.50")),
        ],
        max_risk_pct_per_trade=5.0,
        daily_loss_cap=Decimal(500),
        max_open_exposure=Decimal(50_000),
        max_open_positions=5,
        max_orders_per_hour=20,
        drawdown_ceiling_pct=10.0,
        accept_kronos_only=True,
    )


async def build(
    tmp_path: Path,
    *,
    symbols: tuple[str, ...] = ("XAUUSD",),
    client: StubForecastClient | None = None,
    provider: FakeProvider | None = None,
) -> tuple[Pipeline, FakeBus, ReplayBroker, StubForecastClient]:
    store, bus = FakeStore(), FakeBus()
    prov = provider or FakeProvider({(s, "5m"): tape() for s in symbols})

    data = DataService(
        provider=prov,
        store=store,
        bus=bus,
        universe=[SymbolSpec(symbol=s, timeframe="5m", venue="test") for s in symbols],
    )

    broker = ReplayBroker(
        expected_login="REPLAY",
        default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
    )
    for s in symbols:
        broker.load_tape(s, tape())
    await broker.connect()

    gate = ReconciliationGate()
    gate.record(
        await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="desk_start")
    )
    desk = DeskService(
        broker=broker,
        bus=bus,
        mandate=mandate(),
        runtime=DeskRuntime(
            mode=ExecutionMode.DEMO, equity=Decimal(10_000), peak_equity=Decimal(10_000)
        ),
        gate=gate,
        wal=ModeWAL(tmp_path / "mode.json"),
        thresholds=DemotionThresholds(
            daily_loss_cap=Decimal(500),
            drawdown_ceiling_pct=10.0,
            slippage_baseline_bps=3.0,
            max_forecast_age_seconds=900.0,
        ),
        max_dispersion=MAX_DISPERSION,
    )

    fc = client or StubForecastClient()
    pipeline = Pipeline(
        data=data,
        bus=bus,
        forecaster=fc,
        desk=desk,
        broker=broker,
        governor=TokenGovernor(
            pricing=ModelPricing(input_per_mtok=Decimal(3), output_per_mtok=Decimal(15)),
            hard_cap_usd_per_day=Decimal("1.00"),
            per_debate_ceiling_usd=Decimal("0.30"),
            typical_debate_cost_usd=Decimal("0.05"),
        ),
        council=FakeCouncil(),
        config=PipelineConfig(
            max_dispersion=MAX_DISPERSION,
            ranking=RankingPolicy(min_edge_score=0.0, max_debates_per_cycle=5),
        ),
    )
    return pipeline, bus, broker, fc


class TestTheTickRunsEndToEnd:
    async def test_bars_reach_the_broker(self, tmp_path: Path) -> None:
        """The claim this whole module exists to make: the parts compose when
        something actually calls them."""
        pipeline, bus, broker, _ = await build(tmp_path)
        result = await pipeline.tick(OPEN)

        assert result.completed, result.summary()
        assert result.snapshots == 1
        assert result.forecasts == 1
        assert result.consensus == 1
        # `traded + refused == 1` was the original assertion and it was too
        # weak: it held even when EVERY order was refused. A smoke run then
        # showed 0 trades against a bug this suite had called green.
        assert result.traded == 1, f"nothing reached the broker: {result.notes}"
        assert broker.stats.orders_placed == 1

    async def test_every_stage_leaves_an_audit_trail(self, tmp_path: Path) -> None:
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(OPEN)

        streams = {s for s, _ in bus.published}
        assert "market.snapshot.v1" in streams
        assert any(s.startswith("order.") for s in streams), "the desk's decision is recorded"

    async def test_multiple_symbols_all_flow(self, tmp_path: Path) -> None:
        pipeline, _, _, fc = await build(tmp_path, symbols=("XAUUSD", "EURUSD"))
        result = await pipeline.tick(OPEN)
        assert result.snapshots == 2
        assert sorted(fc.calls) == ["EURUSD", "XAUUSD"]


class TestABrokenStageIsNotAQuietMarket:
    async def test_one_failing_symbol_is_stale_not_dropped(self, tmp_path: Path) -> None:
        pipeline, _, _, _ = await build(
            tmp_path,
            symbols=("XAUUSD", "EURUSD"),
            client=StubForecastClient(fail_symbols={"EURUSD"}),
        )
        result = await pipeline.tick(OPEN)

        assert result.completed
        assert result.forecasts == 1
        assert "EURUSD" in result.stale_symbols, "a failed symbol must be NAMED"

    async def test_every_symbol_failing_abandons_the_tick(self, tmp_path: Path) -> None:
        """A broken forecaster must not produce a serene '0 decisions' that
        reads identically to a calm market."""
        pipeline, _, broker, _ = await build(tmp_path, client=StubForecastClient(fail_all=True))
        result = await pipeline.tick(OPEN)

        assert not result.completed
        assert result.abandoned_at == "forecast"
        assert "ABANDONED" in result.summary()
        assert broker.stats.orders_placed == 0

    async def test_no_snapshots_abandons_before_forecasting(self, tmp_path: Path) -> None:
        """Forecasting a window that was never written would produce a
        confident number about nothing."""
        pipeline, _, _, fc = await build(tmp_path, provider=FakeProvider({}))
        result = await pipeline.tick(OPEN)

        assert not result.completed
        assert result.abandoned_at == "data"
        assert fc.calls == [], "nothing may be forecast when nothing was stored"

    async def test_a_closed_market_is_abandoned_not_failed(self, tmp_path: Path) -> None:
        pipeline, _, broker, _ = await build(tmp_path)
        saturday = datetime(2026, 7, 18, 6, 0, tzinfo=UTC)
        result = await pipeline.tick(saturday)

        assert not result.completed
        assert "market closed" in " ".join(result.notes)
        assert broker.stats.orders_placed == 0


class TestNominalTimeIsNotWallClock:
    async def test_a_historical_tick_still_trades(self, tmp_path: Path) -> None:
        """`ts` is the tick's NOMINAL time and may be historical - a replay, a
        backtest, a test. Measuring forecast AGE against it made every order
        look weeks stale and get refused, while in production the two agree
        closely enough that the mistake never surfaced."""
        pipeline, _, broker, _ = await build(tmp_path)
        result = await pipeline.tick(OPEN)  # OPEN is in the past

        assert result.traded >= 1, (
            f"a historical tick must still trade; refused with {result.notes}"
        )


class TestOrderingIsPreserved:
    async def test_the_desk_never_sees_a_vetoed_consensus(self, tmp_path: Path) -> None:
        """The divergence rule already decided and already recorded it.
        Re-submitting would ask the mandate to re-refuse a settled question."""
        from danos_decision import ContraryCouncil

        pipeline, _, broker, _ = await build(tmp_path)
        pipeline._council = ContraryCouncil()  # noqa: SLF001

        result = await pipeline.tick(OPEN)
        assert result.refused >= 1
        assert broker.stats.orders_placed == 0


class TestScheduler:
    async def _noop(self) -> TickResult:
        return TickResult(started_at=OPEN)

    async def test_a_bounded_run_does_not_sleep_after_its_final_pass(self) -> None:
        """A one-pass dry run took FIFTEEN MINUTES to exit, at zero CPU,
        looking exactly like a hang.

        The bound is checked at the top of the loop and the sleeps are at the
        bottom, so the scheduler slept a full cadence after its last pass
        before noticing it was finished. `request_stop` was unaffected - the
        sleep wakes on it - so production shutdown always worked and nothing
        pointed at this.
        """
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        sched = Scheduler(
            self._noop, cadence_seconds=900, respect_sessions=False, sleeper=record
        )
        stats = await sched.run(max_passes=1)

        assert stats.ticks == 1
        assert slept == [], f"slept {slept} on the way out of a bounded run"

    async def test_a_closed_market_does_not_sleep_out_a_bounded_run_either(self) -> None:
        """The market-closed branch has its own sleep and its own copy of the
        same mistake - and it is the branch a weekend dry run actually hits."""
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        sched = Scheduler(
            self._noop,
            cadence_seconds=900,
            respect_sessions=True,
            sleeper=record,
            clock=lambda: datetime(2026, 8, 1, 12, 0, tzinfo=UTC),  # Saturday
        )
        stats = await sched.run(max_passes=1)

        assert stats.skipped_closed == 1
        assert slept == []

    async def test_an_unbounded_run_still_sleeps_between_passes(self) -> None:
        """The fix must not turn the cadence into a hot loop."""
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        sched = Scheduler(
            self._noop, cadence_seconds=900, respect_sessions=False, sleeper=record
        )
        await sched.run(max_passes=3)

        # Two gaps between three passes, and none after the last.
        assert len(slept) == 2
        assert all(s > 0 for s in slept)

    async def test_it_runs_the_requested_number_of_ticks(self) -> None:
        calls = []

        async def tick() -> TickResult:
            calls.append(1)
            return TickResult(started_at=OPEN)

        sched = Scheduler(tick, cadence_seconds=900, respect_sessions=False, sleeper=self._instant)
        stats = await sched.run(max_passes=3)
        assert len(calls) == 3
        assert stats.ticks == 3

    async def test_a_raising_tick_does_not_kill_the_loop(self) -> None:
        """One bad cycle is a bad cycle, not a dead desk."""
        n = 0

        async def tick() -> TickResult:
            nonlocal n
            n += 1
            if n == 2:
                msg = "provider exploded"
                raise RuntimeError(msg)
            return TickResult(started_at=OPEN)

        sched = Scheduler(tick, cadence_seconds=900, respect_sessions=False, sleeper=self._instant)
        stats = await sched.run(max_passes=4)

        assert stats.ticks == 4, "the loop kept going"
        assert stats.failures == 1
        assert stats.consecutive_failures == 0, "a later success resets the streak"
        assert "RAISED RuntimeError" in " ".join(stats.history)

    async def test_consecutive_failures_are_tracked_for_escalation(self) -> None:
        """A loop that fails silently every tick forever looks exactly like a
        loop that is working."""

        async def always_fails() -> TickResult:
            msg = "still broken"
            raise RuntimeError(msg)

        sched = Scheduler(
            always_fails, cadence_seconds=900, respect_sessions=False, sleeper=self._instant
        )
        stats = await sched.run(max_passes=4)
        assert stats.consecutive_failures == 4
        assert stats.last_error is not None

    async def test_an_overrunning_tick_is_not_queued(self) -> None:
        """A backlog of stale ticks is worse than a skipped one: it has the
        desk acting on windows that closed twenty minutes ago."""
        slept: list[float] = []
        clock = {"t": OPEN}

        async def slow_tick() -> TickResult:
            clock["t"] += timedelta(seconds=1000)  # longer than the cadence
            return TickResult(started_at=OPEN)

        async def sleeper(s: float) -> None:
            slept.append(s)

        sched = Scheduler(
            slow_tick,
            cadence_seconds=900,
            respect_sessions=False,
            sleeper=sleeper,
            clock=lambda: clock["t"],
        )
        stats = await sched.run(max_passes=2)

        assert stats.overruns == 2
        assert slept == [], "an overrunning tick must not sleep before the next"

    async def test_a_closed_market_sleeps_instead_of_ticking(self) -> None:
        calls = []

        async def tick() -> TickResult:
            calls.append(1)
            return TickResult(started_at=OPEN)

        saturday = datetime(2026, 7, 18, 6, 0, tzinfo=UTC)
        sched = Scheduler(
            tick,
            cadence_seconds=900,
            respect_sessions=True,
            sleeper=self._instant,
            clock=lambda: saturday,
        )
        # This is the case that used to hang: the closed-market branch never
        # increments the tick count, so a tick-based bound never fired.
        stats = await sched.run(max_passes=5)

        assert calls == [], "a closed market must not tick"
        assert stats.skipped_closed == 5

    async def test_stop_is_honoured(self) -> None:
        sched = Scheduler(
            self._noop, cadence_seconds=900, respect_sessions=False, sleeper=self._instant
        )
        sched.request_stop()
        stats = await sched.run(max_passes=10)
        assert stats.ticks == 0, "a stop before the first tick runs nothing"

    def test_a_zero_cadence_is_refused(self) -> None:
        with pytest.raises(ValueError, match="cadence_seconds"):
            Scheduler(self._noop, cadence_seconds=0)

    # ── helpers ─────────────────────────────────────────────────────────────
    async def _instant(self, seconds: float) -> None:
        return


class TestBridgeStalenessReachesTheDesk:
    async def test_a_silent_bridge_is_reported_not_retried(self, tmp_path: Path) -> None:
        """BRIDGE_STALENESS exists as a demotion trigger, the desk accepts
        bridge_staleness_seconds, the threshold is 120s - and every call site
        passed 0.0. A bridge that vanished produced no demotion at all."""
        pipeline, _, _, _ = await build(tmp_path)

        seen: list[float] = []
        original = pipeline._desk.handle  # noqa: SLF001

        async def spy(consensus, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(kwargs["bridge_staleness_seconds"])
            return await original(consensus, **kwargs)

        pipeline._desk.handle = spy  # type: ignore[method-assign]  # noqa: SLF001

        class SilentBroker:
            seconds_since_last_success = 999.0

        pipeline._broker = SilentBroker()  # noqa: SLF001
        await pipeline.tick(OPEN)

        assert seen, "the desk was never called"
        assert seen[0] == 999.0, "the desk must hear how long the bridge has been silent"

    async def test_a_broker_without_staleness_reports_zero(self, tmp_path: Path) -> None:
        """ReplayBroker has no staleness concept. Absent must read as FRESH,
        not as infinitely stale, or replay would demote on every tick."""
        pipeline, _, _, _ = await build(tmp_path)
        result = await pipeline.tick(OPEN)
        assert result.traded == 1

    async def test_infinity_is_reported_as_fresh_not_infinite(self, tmp_path: Path) -> None:
        """A bridge that has never answered reports inf. Passing that to the
        desk would be a float the demotion arithmetic cannot compare sensibly,
        so the pipeline translates it - the CONNECT step is what refuses a
        bridge that never answered, not the staleness number."""
        from danos_runner.pipeline import _bridge_staleness

        class NeverAnswered:
            seconds_since_last_success = float("inf")

        assert _bridge_staleness(NeverAnswered()) == 0.0
        assert _bridge_staleness(object()) == 0.0


class TestEveryDecisionIsRecorded:
    """consensus.score.v1 was defined in contracts, read by the shadow
    promotion gate, read by the dashboard's decisions panel, named in the
    desk's own header diagram - and written by nothing.

    Three consumers of an event no producer produced. Shadow could never
    promote (its gate counts these and the count was structurally zero), the
    dashboard's decisions panel was permanently empty, and the audit trail had
    a hole exactly where the reasoning between a forecast and a fill lives.
    """

    async def test_a_consensus_is_published(self, tmp_path: Path) -> None:
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        published = [s for s, _ in bus.published if s == ConsensusScore.EVENT]
        assert published, "the decision stage published no consensus.score.v1"

    async def test_a_VETOED_consensus_is_published_too(self, tmp_path: Path) -> None:
        """Published from the pipeline rather than the desk because a
        divergence veto never reaches the desk - and it is the decision most
        worth having a record of. _submit's own comment claimed it was
        'already recorded'."""
        from danos_decision import ContraryCouncil

        pipeline, bus, _, _ = await build(tmp_path)
        pipeline._council = ContraryCouncil()  # noqa: SLF001
        await pipeline.tick(now=OPEN)

        scores = [
            e.payload for s, e in bus.published if s == ConsensusScore.EVENT
        ]
        assert scores
        assert any(s.outcome is ConsensusOutcome.DIVERGENCE for s in scores)

    async def test_one_event_per_score_not_per_trade(self, tmp_path: Path) -> None:
        """The count is what the shadow gate reads. If only traded decisions
        were recorded, a desk that correctly refused everything would look
        like a desk that decided nothing.

        TWO symbols, deliberately. With one, `scores[:1]` is the whole list
        and a mutation publishing only the first score passes - which it did.
        """
        pipeline, bus, _, _ = await build(tmp_path, symbols=("XAUUSD", "EURUSD"))
        result = await pipeline.tick(now=OPEN)

        assert result.consensus >= 2, "the fixture must produce more than one score"

        published = [s for s, _ in bus.published if s == ConsensusScore.EVENT]
        assert len(published) == result.consensus


class TestOneDecisionHasOneTrace:
    """Every stage minted its own trace id. One decision produced three
    unrelated ids - snapshot, forecast, consensus - and the desk minted a
    fourth when the pipeline did not pass one.

    Nothing failed. Each event was written, each id was valid, and the audit
    log looked complete. But `danos trace <id>` could only ever return a
    single event, and the dashboard's trace drawer showed a decision with
    nothing before or after it. The trace id existed and joined nothing.
    """

    async def test_the_forecast_inherits_the_snapshots_trace(
        self, tmp_path: Path
    ) -> None:
        pipeline, bus, _, fc = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        snapshots = {
            e.payload.symbol: e.trace_id
            for s, e in bus.published
            if s == MarketSnapshot.EVENT
        }
        assert snapshots
        for symbol, trace in snapshots.items():
            assert fc.traces[symbol] == trace, f"{symbol} forecast started a new chain"

    async def test_the_consensus_carries_it_too(self, tmp_path: Path) -> None:
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        snapshots = {
            e.payload.symbol: e.trace_id
            for s, e in bus.published
            if s == MarketSnapshot.EVENT
        }
        scores = {
            e.payload.symbol: e.trace_id
            for s, e in bus.published
            if s == ConsensusScore.EVENT
        }
        assert scores
        for symbol, trace in scores.items():
            assert trace == snapshots[symbol]

    async def test_the_whole_chain_shares_ONE_id_per_symbol(
        self, tmp_path: Path
    ) -> None:
        """The property in one assertion: for a given symbol, every event this
        tick produced carries the same trace."""
        pipeline, bus, _, _ = await build(tmp_path, symbols=("XAUUSD", "EURUSD"))
        await pipeline.tick(now=OPEN)

        by_symbol: dict[str, set[str]] = {}
        for _stream, env in bus.published:
            symbol = getattr(env.payload, "symbol", None)
            if symbol is None:
                continue
            by_symbol.setdefault(symbol, set()).add(env.trace_id)

        assert by_symbol
        for symbol, traces in by_symbol.items():
            assert len(traces) == 1, f"{symbol} spread across {len(traces)} traces: {traces}"

    async def test_two_symbols_do_NOT_share_a_trace(self, tmp_path: Path) -> None:
        """A trace identifies one decision, not one tick. Sharing an id across
        symbols would make `danos trace` return every symbol's reasoning at
        once, which is the same as returning none of it."""
        pipeline, bus, _, fc = await build(tmp_path, symbols=("XAUUSD", "EURUSD"))
        await pipeline.tick(now=OPEN)

        assert len(set(fc.traces.values())) == len(fc.traces) >= 2


class TestTheDebateIsKept:
    """The verdict carries the per-agent votes and the council's reasoning. It
    was built on every debate and dropped one line later - consensus.build()
    consumed it and nothing else ever saw it.

    `debates` has had readers since migration 001 and no writer, so the trace
    screen has no debate stage and the council MCP surface returns "no
    transcript" for every id. The forecast was recorded and the consensus was
    recorded; the argument between them was not.
    """

    async def test_a_verdict_is_published(self, tmp_path: Path) -> None:
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        published = [e for s, e in bus.published if s == DebateVerdict.EVENT]
        assert published, "the council debated and nothing recorded it"

    async def test_it_shares_the_decisions_trace(self, tmp_path: Path) -> None:
        """A transcript on its own trace is a transcript you cannot reach from
        the decision it explains."""
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        by_stream: dict[str, dict[str, str]] = {}
        for stream, env in bus.published:
            symbol = getattr(env.payload, "symbol", None)
            if symbol:
                by_stream.setdefault(stream, {})[symbol] = env.trace_id

        for symbol, trace in by_stream[DebateVerdict.EVENT].items():
            assert trace == by_stream[ConsensusScore.EVENT][symbol]

    async def test_the_per_agent_votes_survive(self, tmp_path: Path) -> None:
        """This is what the screen renders: agent name -> its stance."""
        pipeline, bus, _, _ = await build(tmp_path)
        await pipeline.tick(now=OPEN)

        verdicts = [e.payload for s, e in bus.published if s == DebateVerdict.EVENT]
        assert verdicts
        assert isinstance(verdicts[0].agent_votes, dict)

    async def test_the_debate_row_is_written(self, tmp_path: Path) -> None:
        recorded: list[dict[str, object]] = []

        class Recorder:
            async def record(self, **kw: object) -> None:
                recorded.append(kw)

        pipeline, _, _, _ = await build(tmp_path)
        pipeline._debates = Recorder()  # noqa: SLF001
        await pipeline.tick(now=OPEN)

        assert recorded
        assert "transcript" in recorded[0]
        assert recorded[0]["trace_id"]

    async def test_a_failed_record_does_not_break_the_tick(self, tmp_path: Path) -> None:
        """Bookkeeping must never turn a completed debate into an exception on
        the trading path."""
        class Broken:
            async def record(self, **kw: object) -> None:
                msg = "database is down"
                raise RuntimeError(msg)

        pipeline, _, _, _ = await build(tmp_path)
        pipeline._debates = Broken()  # noqa: SLF001
        result = await pipeline.tick(now=OPEN)

        assert result.consensus > 0


class TestEveryModuleAtLeastIMPORTS:
    """A syntax error in projections.py passed mypy, ruff and 887 tests.

    Nothing imports it except `__main__`, which the suite never loads - so the
    only thing that ever executed it was the container, at startup, in
    production. The module that persists the token ledger and the debate
    transcripts was the one with no import coverage at all.

    This is the cheapest possible test and it would have caught it.
    """

    @pytest.mark.parametrize(
        "module",
        [
            "danos_runner.__main__",
            "danos_runner.cli",
            "danos_runner.control",
            "danos_runner.forecast_client",
            "danos_runner.pipeline",
            "danos_runner.projections",
            "danos_runner.scheduler",
            "danos_runner.trace_cli",
        ],
    )
    def test_it_imports(self, module: str) -> None:
        from importlib import import_module

        assert import_module(module)


class TestTheVenueIsNotAGuess:
    """`venue` was hardcoded to "openbb" and stayed there after the feed moved
    to MT5, so every stored snapshot claimed a venue its bars had not come
    from - visible on the trace screen as `VENUE openbb` beside MT5 prices.

    A lie written into an append-only table, and exactly the metadata nobody
    checks until they are reconciling a bad fill.
    """

    def test_it_follows_the_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from danos_runner.__main__ import _universe

        monkeypatch.setenv("DANOS_UNIVERSE", "XAUUSD:5m")
        monkeypatch.delenv("DANOS_VENUE", raising=False)
        assert _universe("mt5")[0].venue == "mt5"
        assert _universe("openbb")[0].venue == "openbb"

    def test_an_explicit_override_still_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A broker whose bars come from one desk and execute on another is a
        real arrangement; the operator can still say so."""
        from danos_runner.__main__ import _universe

        monkeypatch.setenv("DANOS_UNIVERSE", "XAUUSD:5m")
        monkeypatch.setenv("DANOS_VENUE", "ICMarketsSC-Demo")
        assert _universe("mt5")[0].venue == "ICMarketsSC-Demo"

    def test_a_blank_override_does_not_erase_the_venue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unset compose variable arrives as "". A snapshot with no venue at
        all is worse than one with a wrong guess."""
        from danos_runner.__main__ import _universe

        monkeypatch.setenv("DANOS_UNIVERSE", "XAUUSD:5m")
        monkeypatch.setenv("DANOS_VENUE", "")
        assert _universe("mt5")[0].venue == "mt5"


class TestTheContextIsFetchedPerTick:
    """The council's second epistemology. Without it a contrary stance is a
    model arguing with arithmetic, and consensus.classify refuses to call that
    a divergence."""

    async def test_a_context_is_requested_for_every_forecast_symbol(
        self, tmp_path: Path
    ) -> None:
        asked: list[str] = []

        class Source:
            async def context(self, symbol: str) -> MarketContext:
                asked.append(symbol)
                return MarketContext(symbol=symbol, fetched_at=OPEN, source="test")

        pipeline, _, _, _ = await build(tmp_path, symbols=("XAUUSD", "EURUSD"))
        pipeline._context_source = Source()  # noqa: SLF001
        await pipeline.tick(now=OPEN)

        assert sorted(asked) == ["EURUSD", "XAUUSD"]

    async def test_a_context_failure_does_not_end_the_tick(self, tmp_path: Path) -> None:
        """A news outage leaves the quantitative half untouched. The desk keeps
        trading on bars; it just loses the ability to veto."""
        class Broken:
            async def context(self, symbol: str) -> MarketContext:
                msg = "openbb is down"
                raise RuntimeError(msg)

        pipeline, _, _, _ = await build(tmp_path)
        pipeline._context_source = Broken()  # noqa: SLF001
        result = await pipeline.tick(now=OPEN)

        assert result.consensus > 0
        assert any("cannot veto on divergence" in n for n in result.notes)

    async def test_the_failure_is_NAMED_not_silent(self, tmp_path: Path) -> None:
        """A quieter-than-usual day and a day the council was blind look the
        same on a dashboard. The note is the difference."""
        class Broken:
            async def context(self, symbol: str) -> MarketContext:
                raise RuntimeError("boom")

        pipeline, _, _, _ = await build(tmp_path)
        pipeline._context_source = Broken()  # noqa: SLF001
        result = await pipeline.tick(now=OPEN)

        assert any("no market context" in n for n in result.notes)

    async def test_no_source_configured_is_simply_no_context(
        self, tmp_path: Path
    ) -> None:
        """The replay harness and the tests have none, and that must not be an
        error - only a lost veto."""
        pipeline, _, _, _ = await build(tmp_path)
        assert pipeline._context_source is None  # noqa: SLF001
        assert (await pipeline.tick(now=OPEN)).consensus > 0

    async def test_the_context_actually_REACHES_THE_COUNCIL(
        self, tmp_path: Path
    ) -> None:
        """Fetching context and not passing it on is the ORIGINAL BUG in a new
        place: the request would carry None, the verdict would report no
        independent basis, and every divergence would silently degrade to
        PARTIAL while a news feed sat there working.

        Asserted on what the COUNCIL saw, not on what the pipeline fetched.
        """
        seen: list[object] = []

        class Source:
            async def context(self, symbol: str) -> MarketContext:
                return MarketContext(
                    symbol=symbol,
                    fetched_at=OPEN,
                    headlines=[
                        NewsItem(
                            published_at=OPEN, title="Dollar firms", source="wire"
                        )
                    ],
                    source="test",
                )

        class WatchingCouncil:
            async def deliberate(self, request: object) -> object:
                seen.append(request)
                from danos_decision import FakeCouncil

                return await FakeCouncil().deliberate(request)  # type: ignore[arg-type]

        pipeline, _, _, _ = await build(tmp_path)
        pipeline._context_source = Source()  # noqa: SLF001
        pipeline._council = WatchingCouncil()  # type: ignore[assignment]  # noqa: SLF001
        await pipeline.tick(now=OPEN)

        assert seen, "the council was never asked"
        assert all(r.context is not None for r in seen)  # type: ignore[attr-defined]
        assert all(r.has_independent_basis for r in seen)  # type: ignore[attr-defined]
