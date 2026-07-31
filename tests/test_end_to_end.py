"""End to end: bars in, fill or recorded refusal out.

Every other test suite proves one component. This proves they compose - which is
a different claim, and the one that matters. It walks a real signal through the
real objects:

    bars ──► Kronos forecast ──► decision ──► desk ──► L3 ──► broker ──► fill
                                     │            │
                            ranker/governor/       └──► or a recorded refusal
                            council/consensus

M3 has landed, so the consensus step is the REAL decision service now - the
hand-written seam that used to stand in for it is gone. Everything in this file
runs through `run_cycle`.

WHAT THIS FILE IS REALLY FOR: proving that with no LLM configured - which is the
actual state of the system today - DanOS runs the whole pipeline and REFUSES to
trade, for a stated reason, rather than either crashing or quietly trading on
half a decision.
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
    RejectReason,
    Side,
    SymbolRule,
)
from danos_contracts.events import ConsensusScore
from danos_data.ports import FakeBus
from danos_data.providers import Candle, infer_asset_class
from danos_decision import (
    FakeCouncil,
    ModelPricing,
    RankingPolicy,
    TokenGovernor,
    run_cycle,
)
from danos_desk import (
    DemotionThresholds,
    DeskBelief,
    DeskRuntime,
    DeskService,
    ModeWAL,
    ReconciliationGate,
    reconcile,
)
from danos_forecast import FakeForecaster, Forecast

T0 = datetime(2026, 7, 15, tzinfo=UTC)
MAX_DISPERSION = 0.10


def rising_tape(n: int = 60, start: str = "3350", step: str = "0.5") -> list[Candle]:
    px, d = Decimal(start), Decimal(step)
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


async def _consensus_from_forecast(f: Forecast, *, has_llm: bool) -> ConsensusScore:
    """The REAL decision service. The M3 seam that used to live here is gone.

    `has_llm=False` passes no council at all, which is the system's actual
    configuration today: no provider in the vault means no debate, no tokens,
    and a kronos_only outcome that the mandate must explicitly accept.
    """
    result = await run_cycle(
        [f.to_event(snapshot_id="e2e-snapshot")],
        policy=RankingPolicy(min_edge_score=0.0, max_debates_per_cycle=5),
        governor=TokenGovernor(
            pricing=ModelPricing(input_per_mtok=Decimal(3), output_per_mtok=Decimal(15)),
            hard_cap_usd_per_day=Decimal("1.00"),
            per_debate_ceiling_usd=Decimal("0.30"),
            typical_debate_cost_usd=Decimal("0.05"),
        ),
        # A council that agrees with the rising tape. The disagreement paths are
        # proven in the decision service's own suite; here the question is only
        # whether the pieces compose.
        council=FakeCouncil(stance=Side.BUY, confidence=0.80) if has_llm else None,
        max_dispersion=MAX_DISPERSION,
    )
    return result.scores[0]


def _mandate(*, accept_kronos_only: bool = False) -> Mandate:
    return Mandate(
        version=1,
        expires_at=datetime.now(UTC) + timedelta(days=30),
        symbols=[
            SymbolRule(symbol="XAUUSD", asset_class=AssetClass.METAL, max_volume=Decimal("0.50"))
        ],
        max_risk_pct_per_trade=5.0,
        daily_loss_cap=Decimal(500),
        max_open_exposure=Decimal(50_000),
        max_open_positions=5,
        max_orders_per_hour=20,
        drawdown_ceiling_pct=10.0,
        accept_kronos_only=accept_kronos_only,
    )


async def _desk(
    tmp_path: Path, *, mandate: Mandate, tape: list[Candle]
) -> tuple[DeskService, ReplayBroker, FakeBus]:
    broker = ReplayBroker(
        expected_login="REPLAY",
        default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
    )
    broker.load_tape("XAUUSD", tape)
    await broker.connect()

    gate = ReconciliationGate()
    gate.record(
        await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="desk_start")
    )

    bus = FakeBus()
    svc = DeskService(
        broker=broker,
        bus=bus,
        mandate=mandate,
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
    return svc, broker, bus


class TestPipelineComposes:
    async def test_bars_become_a_forecast_become_a_consensus(self) -> None:
        tape = rising_tape()
        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )

        assert f.direction_prob_up > 0.5, "a rising fan should lean long"
        assert f.edge_score > 0
        assert f.dispersion < MAX_DISPERSION

        c = await _consensus_from_forecast(f, has_llm=True)
        assert c.action is Side.BUY
        assert c.suggested_stop is not None
        assert c.suggested_stop < c.suggested_target  # type: ignore[operator]

        # `action is BUY` alone would still hold if the council silently
        # stopped running, so assert the two-epistemology outcome directly.
        # AGREEMENT is unreachable without a verdict.
        assert c.outcome is ConsensusOutcome.AGREEMENT
        assert c.narrative_confidence is not None

    async def test_the_two_configurations_reach_different_outcomes(self) -> None:
        """With a council and without one, the same tape must not produce the
        same verdict - otherwise the council is decorative."""
        tape = rising_tape()
        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        with_llm = await _consensus_from_forecast(f, has_llm=True)
        without = await _consensus_from_forecast(f, has_llm=False)

        assert with_llm.outcome is ConsensusOutcome.AGREEMENT
        assert without.outcome is ConsensusOutcome.KRONOS_ONLY
        assert without.narrative_confidence is None

    async def test_asset_class_flows_from_the_symbol(self) -> None:
        assert infer_asset_class("XAUUSD") is AssetClass.METAL


class TestNoLlmIsSafeNotBroken:
    """THE ACTUAL STATE OF THE SYSTEM TODAY. No LLM key is configured, so no
    debate runs. The pipeline must complete and REFUSE, not crash and not trade.
    """

    async def test_kronos_only_is_refused_by_default(self, tmp_path: Path) -> None:
        tape = rising_tape()
        svc, broker, bus = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=False),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        assert out.rejected is RejectReason.CONSENSUS_DIVERGENCE_VETO
        assert broker.stats.orders_placed == 0, "no LLM must mean no trade"

        rejects = [e for s, e in bus.published if s == "order.rejected.v1"]
        assert len(rejects) == 1, "the refusal is RECORDED, not silent"
        assert rejects[0].payload.reason is RejectReason.CONSENSUS_DIVERGENCE_VETO

    async def test_the_operator_can_opt_in_explicitly(self, tmp_path: Path) -> None:
        """Trading on a forecast with no narrative check is a CHOICE, made in
        the mandate, not a default that happens because nobody configured one."""
        tape = rising_tape()
        svc, broker, _ = await _desk(tmp_path, mandate=_mandate(accept_kronos_only=True), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=False),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        assert out.traded
        assert broker.stats.orders_placed == 1


class TestFullChainWithConsensus:
    async def test_a_clean_signal_walks_the_whole_pipeline(self, tmp_path: Path) -> None:
        tape = rising_tape()
        svc, broker, bus = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=True),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        assert out.traded
        assert out.fill is not None
        assert broker.stats.orders_placed == 1

        streams = [s for s, _ in bus.published]
        assert streams == ["order.intent.v1", "order.validated.v1", "fill.v1"], (
            "intent, validation and fill, in that order"
        )

    async def test_one_trace_id_ties_the_entire_chain(self, tmp_path: Path) -> None:
        """The forensic primitive. 'Why did it take that trade in March' is one
        indexed query, or it is nothing."""
        tape = rising_tape()
        svc, _, bus = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        await svc.handle(
            await _consensus_from_forecast(f, has_llm=True),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        traces = {e.trace_id for _, e in bus.published}
        assert len(traces) == 1

    async def test_the_fill_carries_real_execution_cost(self, tmp_path: Path) -> None:
        """A pipeline that reports costless fills is a pipeline lying to you."""
        tape = rising_tape()
        svc, _, _ = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=True),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        assert out.fill is not None
        assert out.fill.slippage_bps > 0, "a buy fills worse than mid, always"
        assert out.fill.fee > 0


class TestDispersionGovernsSize:
    @pytest.mark.parametrize(
        ("spread", "expect_trade"),
        [(0.0005, True), (0.30, False)],
    )
    async def test_an_unpredictable_market_sizes_itself_out(
        self, tmp_path: Path, spread: float, expect_trade: bool
    ) -> None:
        """Not more trades. Fewer and better-sized ones - which is the whole
        argument for sampling instead of point-estimating."""
        tape = rising_tape()
        svc, broker, _ = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=spread).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=True),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=10.0,
        )

        assert out.traded is expect_trade
        assert broker.stats.orders_placed == (1 if expect_trade else 0)


class TestReplayAccumulatesEvidence:
    async def test_many_cycles_produce_countable_statistics(self, tmp_path: Path) -> None:
        """The point of the harness: turning claims into numbers.

        The SLK source asserts 70-80% win rates with no sample behind it. This
        is the machinery that would either support that or refute it - on your
        instruments, with your costs.
        """
        tape = rising_tape(n=200)
        svc, broker, _ = await _desk(tmp_path, mandate=_mandate(), tape=tape)
        forecaster = FakeForecaster(drift=0.004, spread=0.001)

        for _ in range(25):
            f = await forecaster.forecast("XAUUSD", tape, horizon_bars=12, sample_count=30)
            await svc.handle(
                await _consensus_from_forecast(f, has_llm=True),
                entry_price=tape[-1].close,
                dispersion=f.dispersion,
                asset_class=AssetClass.METAL,
                forecast_age_seconds=10.0,
            )
            broker.advance("XAUUSD")

        assert broker.stats.orders_placed > 0
        assert broker.stats.bars_replayed > 0
        assert broker.stats.slippage_samples
        assert broker.stats.median_slippage_bps > 0

    async def test_the_TIGHTEST_mandate_cap_governs(self, tmp_path: Path) -> None:
        """A mandate limit that never engages is a limit nobody has tested.

        With max_open_positions=5 and max_orders_per_hour=20, the POSITION cap
        is tighter and therefore the one that must bite - the rate cap is never
        reached because the desk is already full. Asserting the rate cap here
        would be asserting that the looser limit wins, which is backwards.
        """
        tape = rising_tape(n=200)
        svc, _, _ = await _desk(tmp_path, mandate=_mandate(), tape=tape)
        forecaster = FakeForecaster(drift=0.004, spread=0.001)

        rejected: list[RejectReason] = []
        for _ in range(40):
            f = await forecaster.forecast("XAUUSD", tape, horizon_bars=12, sample_count=30)
            out = await svc.handle(
                await _consensus_from_forecast(f, has_llm=True),
                entry_price=tape[-1].close,
                dispersion=f.dispersion,
                asset_class=AssetClass.METAL,
                forecast_age_seconds=10.0,
            )
            if out.rejected:
                rejected.append(out.rejected)

        assert rejected, "unbounded trading means no cap engaged at all"
        assert RejectReason.EXPOSURE_CAP_REACHED in rejected
        assert RejectReason.ORDER_RATE_CAP_REACHED not in rejected, (
            "the desk fills up before it can trade fast enough to hit the rate cap"
        )

    async def test_the_rate_cap_bites_when_it_IS_the_tightest(self, tmp_path: Path) -> None:
        """Same desk, mandate loosened on positions and tightened on rate, so
        the other limit becomes the governing one. Both caps are real."""
        tape = rising_tape(n=200)
        mandate = Mandate(
            version=1,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            symbols=[
                SymbolRule(
                    symbol="XAUUSD", asset_class=AssetClass.METAL, max_volume=Decimal("0.50")
                )
            ],
            max_risk_pct_per_trade=5.0,
            daily_loss_cap=Decimal(500),
            max_open_exposure=Decimal(500_000),
            max_open_positions=500,  # effectively unbounded
            max_orders_per_hour=3,  # now the tightest thing in the mandate
            drawdown_ceiling_pct=10.0,
        )
        svc, _, _ = await _desk(tmp_path, mandate=mandate, tape=tape)
        forecaster = FakeForecaster(drift=0.004, spread=0.001)

        rejected: list[RejectReason] = []
        for _ in range(10):
            f = await forecaster.forecast("XAUUSD", tape, horizon_bars=12, sample_count=30)
            out = await svc.handle(
                await _consensus_from_forecast(f, has_llm=True),
                entry_price=tape[-1].close,
                dispersion=f.dispersion,
                asset_class=AssetClass.METAL,
                forecast_age_seconds=10.0,
            )
            if out.rejected:
                rejected.append(out.rejected)

        assert RejectReason.ORDER_RATE_CAP_REACHED in rejected


class TestStaleDataStopsTheDesk:
    async def test_a_stale_forecast_is_refused(self, tmp_path: Path) -> None:
        """Forecasting from a frozen tape is worse than not forecasting: it
        produces a confident number from information that is no longer true."""
        tape = rising_tape()
        svc, broker, _ = await _desk(tmp_path, mandate=_mandate(), tape=tape)

        f = await FakeForecaster(drift=0.004, spread=0.001).forecast(
            "XAUUSD", tape, horizon_bars=12, sample_count=30
        )
        out = await svc.handle(
            await _consensus_from_forecast(f, has_llm=True),
            entry_price=tape[-1].close,
            dispersion=f.dispersion,
            asset_class=AssetClass.METAL,
            forecast_age_seconds=99_999.0,
        )

        assert out.rejected is RejectReason.STALE_FORECAST
        assert broker.stats.orders_placed == 0
