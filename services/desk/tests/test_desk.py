"""The desk loop: every exit path, and the safety ordering that makes it safe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from danos_broker import ReplayBroker, ReplayCosts
from danos_broker.adapter import AccountMismatchError, BrokerUnavailableError
from danos_contracts import (
    AssetClass,
    ConsensusOutcome,
    DemotionTrigger,
    ExecutionMode,
    Mandate,
    RejectReason,
    Side,
    SymbolRule,
)
from danos_contracts.events import ConsensusScore
from danos_data.ports import FakeBus
from danos_data.providers import Candle
from danos_desk import (
    DemotionThresholds,
    DeskBelief,
    DeskObservation,
    DeskRuntime,
    DeskService,
    ModeWAL,
    ReconciliationGate,
    evaluate,
    reconcile,
)
from danos_desk.killfile import KillFile
from danos_desk.service import FILL_STREAM, REJECTED_STREAM

T0 = datetime(2026, 7, 15, tzinfo=UTC)


def mandate(**over: object) -> Mandate:
    base: dict[str, object] = {
        "version": 1,
        "expires_at": datetime.now(UTC) + timedelta(days=30),
        "symbols": [
            SymbolRule(symbol="XAUUSD", asset_class=AssetClass.METAL, max_volume=Decimal("0.50"))
        ],
        "max_risk_pct_per_trade": 2.0,
        "daily_loss_cap": Decimal(200),
        "max_open_exposure": Decimal(5000),
        "max_open_positions": 3,
        "max_orders_per_hour": 10,
        "drawdown_ceiling_pct": 8.0,
    }
    base.update(over)
    return Mandate(**base)  # type: ignore[arg-type]


def thresholds(**over: object) -> DemotionThresholds:
    base: dict[str, object] = {
        "daily_loss_cap": Decimal(200),
        "drawdown_ceiling_pct": 8.0,
        "slippage_baseline_bps": 3.0,
        "max_forecast_age_seconds": 900.0,
    }
    base.update(over)
    return DemotionThresholds(**base)  # type: ignore[arg-type]


def consensus(
    *,
    outcome: ConsensusOutcome = ConsensusOutcome.AGREEMENT,
    action: Side | None = Side.BUY,
    size_mult: float = 1.0,
    stop: str | None = "3340",
) -> ConsensusScore:
    return ConsensusScore(
        symbol="XAUUSD",
        outcome=outcome,
        action=action,
        confidence=0.82,
        size_multiplier=size_mult,
        suggested_stop=Decimal(stop) if stop else None,
        suggested_target=Decimal("3380"),
        kronos_direction_prob_up=0.78,
        narrative_confidence=0.80,
    )


def bars(n: int = 30) -> list[Candle]:
    return [
        Candle(
            ts=T0 + timedelta(minutes=5 * i),
            open=Decimal(3350),
            high=Decimal(3355),
            low=Decimal(3345),
            close=Decimal(3350),
        )
        for i in range(n)
    ]


async def build(
    tmp_path: Path,
    *,
    mode: ExecutionMode = ExecutionMode.DEMO,
    gate_open: bool = True,
    m: Mandate | None = None,
    th: DemotionThresholds | None = None,
    runtime_over: dict[str, object] | None = None,
) -> tuple[DeskService, ReplayBroker, FakeBus, DeskRuntime]:
    broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal("0.30")))
    broker.load_tape("XAUUSD", bars())
    await broker.connect()

    bus = FakeBus()
    gate = ReconciliationGate()
    if gate_open:
        gate.record(await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="test"))

    r_kw: dict[str, object] = {
        "mode": mode,
        "equity": Decimal(10_000),
        "peak_equity": Decimal(10_000),
    }
    r_kw.update(runtime_over or {})
    runtime = DeskRuntime(**r_kw)  # type: ignore[arg-type]

    svc = DeskService(
        broker=broker,
        bus=bus,
        mandate=m or mandate(),
        runtime=runtime,
        gate=gate,
        wal=ModeWAL(tmp_path / "mode.json"),
        thresholds=th or thresholds(),
        max_dispersion=0.10,
        # Pointed INSIDE tmp_path, always. The default is /data/runtime/KILL,
        # and a developer who happens to have that file would otherwise see
        # every desk test halt for a reason no test mentions.
        killfile=KillFile(tmp_path / "KILL"),
    )
    return svc, broker, bus, runtime


DEFAULTS = {
    "entry_price": Decimal(3350),
    "dispersion": 0.02,
    "asset_class": AssetClass.METAL,
    "forecast_age_seconds": 10.0,
}


class TestSafetyOrdering:
    """The cheapest, most absolute checks come first. A killed desk must never
    reach position sizing; an unreconciled one must never reach the broker."""

    async def test_kill_switch_beats_everything(self, tmp_path: Path) -> None:
        svc, broker, _, runtime = await build(tmp_path)
        runtime.kill_switch_active = True
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted
        assert broker.stats.orders_placed == 0

    async def test_the_kill_FILE_beats_everything_too(self, tmp_path: Path) -> None:
        """`touch data/runtime/KILL` with no database, no runner and no admin
        page. This is the switch that has to work when the others cannot."""
        svc, broker, _, _ = await build(tmp_path)
        (tmp_path / "KILL").write_text("spread blew out")

        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted
        assert "spread blew out" in out.detail
        assert broker.stats.orders_placed == 0

    async def test_the_kill_file_is_checked_FIRST_not_merely_eventually(
        self, tmp_path: Path
    ) -> None:
        """The assertion is on WHICH reason wins, not on whether it stopped.

        Every later check also stops the desk, so "did it place an order" is
        satisfied wherever this check sits - a mutation moving it below the
        reconciliation gate passed a suite of eleven tests. With the gate
        CLOSED and the file present, the outcome must be `halted` with the
        kill reason, not `held` with "unreconciled". An operator who pulled
        the switch and reads "unreconciled" learns the switch did nothing.
        """
        svc, broker, _, _ = await build(tmp_path, gate_open=False)
        (tmp_path / "KILL").write_text("pulled by hand")

        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted, "the kill file must outrank the reconciliation gate"
        assert not out.held
        assert "pulled by hand" in out.detail
        assert broker.stats.orders_placed == 0

    async def test_it_outranks_a_live_mode_and_a_confident_consensus(
        self, tmp_path: Path
    ) -> None:
        svc, broker, _, _ = await build(tmp_path, mode=ExecutionMode.MICRO_LIVE)
        (tmp_path / "KILL").touch()

        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted
        assert broker.stats.orders_placed == 0

    async def test_rearm_does_NOT_clear_the_kill_file(self, tmp_path: Path) -> None:
        """Nothing inside the system deletes it. Removing the file is a
        deliberate act on the host, which is the property that makes it worth
        having as the last resort."""
        svc, broker, _, _ = await build(tmp_path)
        (tmp_path / "KILL").touch()
        svc.rearm("dan")

        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted
        assert (tmp_path / "KILL").exists()
        assert broker.stats.orders_placed == 0

    async def test_removing_the_file_lets_the_desk_work_again(
        self, tmp_path: Path
    ) -> None:
        """No restart, no re-arm, no endpoint. The switch is the file."""
        svc, broker, _, _ = await build(tmp_path)
        kill = tmp_path / "KILL"
        kill.touch()
        assert (await svc.handle(consensus(), **DEFAULTS)).halted  # type: ignore[arg-type]

        kill.unlink()
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert not out.halted

    async def test_unreconciled_desk_holds_every_signal(self, tmp_path: Path) -> None:
        svc, broker, _, _ = await build(tmp_path, gate_open=False)
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.held
        assert broker.stats.orders_placed == 0

    @pytest.mark.parametrize("mode", [ExecutionMode.SHADOW, ExecutionMode.PAPER])
    async def test_non_sending_modes_place_nothing(
        self, tmp_path: Path, mode: ExecutionMode
    ) -> None:
        svc, broker, _, _ = await build(tmp_path, mode=mode)
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert not out.traded
        assert broker.stats.orders_placed == 0


class TestConsensusVeto:
    async def test_divergence_is_a_hard_veto(self, tmp_path: Path) -> None:
        """Two epistemologies disagreeing is the most informative outcome the
        system produces. It is a veto, not a downgrade."""
        svc, broker, _, _ = await build(tmp_path)
        out = await svc.handle(
            consensus(outcome=ConsensusOutcome.DIVERGENCE, action=None),
            **DEFAULTS,  # type: ignore[arg-type]
        )
        assert out.vetoed
        assert broker.stats.orders_placed == 0

    async def test_no_action_places_nothing(self, tmp_path: Path) -> None:
        svc, broker, _, _ = await build(tmp_path)
        out = await svc.handle(consensus(action=None), **DEFAULTS)  # type: ignore[arg-type]
        assert out.vetoed
        assert broker.stats.orders_placed == 0


class TestSizing:
    async def test_dispersion_at_the_ceiling_sizes_to_zero(self, tmp_path: Path) -> None:
        svc, broker, _, _ = await build(tmp_path)
        kw = {**DEFAULTS, "dispersion": 0.10}
        out = await svc.handle(consensus(), **kw)  # type: ignore[arg-type]
        assert out.vetoed
        assert broker.stats.orders_placed == 0

    async def test_size_never_exceeds_the_mandate_cap(self, tmp_path: Path) -> None:
        """Dispersion and consensus are both CEILINGS. Nothing can make a
        position larger than the mandate allows."""
        svc, _, bus, _ = await build(tmp_path)
        kw = {**DEFAULTS, "dispersion": 0.0}
        await svc.handle(consensus(size_mult=1.0), **kw)  # type: ignore[arg-type]
        fills = [e for s, e in bus.published if s == FILL_STREAM]
        assert fills
        assert fills[0].payload.volume <= Decimal("0.50")

    async def test_wider_dispersion_sizes_smaller(self, tmp_path: Path) -> None:
        svc_a, _, bus_a, _ = await build(tmp_path / "a")
        await svc_a.handle(consensus(), **{**DEFAULTS, "dispersion": 0.01})  # type: ignore[arg-type]
        svc_b, _, bus_b, _ = await build(tmp_path / "b")
        await svc_b.handle(consensus(), **{**DEFAULTS, "dispersion": 0.08})  # type: ignore[arg-type]

        tight = [e for s, e in bus_a.published if s == FILL_STREAM][0].payload.volume
        wide = [e for s, e in bus_b.published if s == FILL_STREAM][0].payload.volume
        assert wide < tight

    async def test_a_consensus_with_no_stop_is_refused_not_invented(self, tmp_path: Path) -> None:
        svc, _, _, _ = await build(tmp_path)
        with pytest.raises(ValueError, match="refusing to invent"):
            await svc.handle(consensus(stop=None), **DEFAULTS)  # type: ignore[arg-type]


class TestL3IsInThePath:
    async def test_mandate_rejection_stops_the_order(self, tmp_path: Path) -> None:
        svc, broker, bus, _ = await build(tmp_path, m=mandate(max_risk_pct_per_trade=0.001))
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]

        assert out.rejected is RejectReason.RISK_PCT_EXCEEDS_CAP
        assert broker.stats.orders_placed == 0
        rejects = [e for s, e in bus.published if s == REJECTED_STREAM]
        assert len(rejects) == 1
        assert rejects[0].payload.reason is RejectReason.RISK_PCT_EXCEEDS_CAP

    async def test_a_rejection_is_an_EVENT_not_silence(self, tmp_path: Path) -> None:
        """A signal that produced no trade is not nothing. Every exit path
        carries a machine-readable reason."""
        svc, _, bus, _ = await build(tmp_path, m=mandate(max_orders_per_hour=1))
        svc.runtime.orders_last_hour = 5
        await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        rejects = [e for s, e in bus.published if s == REJECTED_STREAM]
        assert rejects[0].payload.reason is RejectReason.ORDER_RATE_CAP_REACHED

    async def test_kronos_only_is_refused_by_default(self, tmp_path: Path) -> None:
        svc, broker, _, _ = await build(tmp_path)
        out = await svc.handle(
            consensus(outcome=ConsensusOutcome.KRONOS_ONLY),
            **DEFAULTS,  # type: ignore[arg-type]
        )
        assert out.rejected is RejectReason.CONSENSUS_DIVERGENCE_VETO
        assert broker.stats.orders_placed == 0


class TestHappyPath:
    async def test_a_clean_signal_fills_and_is_audited(self, tmp_path: Path) -> None:
        svc, broker, bus, _ = await build(tmp_path)
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]

        assert out.traded
        assert out.fill is not None
        assert broker.stats.orders_placed == 1

        streams = [s for s, _ in bus.published]
        assert "order.intent.v1" in streams
        assert "order.validated.v1" in streams
        assert FILL_STREAM in streams

    async def test_one_trace_ties_the_whole_chain(self, tmp_path: Path) -> None:
        svc, _, bus, _ = await build(tmp_path)
        await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        traces = {e.trace_id for _, e in bus.published}
        assert len(traces) == 1, "intent, validation and fill share one decision chain"


class TestBrokerFailures:
    async def test_account_mismatch_engages_the_kill_switch(self, tmp_path: Path) -> None:
        """Never retried, never softened. The bridge is pointed at the wrong
        account and the only safe action is to stop."""

        class Wrong(ReplayBroker):
            async def place(self, order):  # type: ignore[no-untyped-def]
                msg = "wrong account"
                raise AccountMismatchError(msg)

        broker = Wrong(default_costs=ReplayCosts(spread_points=Decimal("0.30")))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()

        gate = ReconciliationGate()
        gate.record(await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="t"))
        svc = DeskService(
            broker=broker,
            bus=FakeBus(),
            mandate=mandate(),
            runtime=DeskRuntime(
                mode=ExecutionMode.DEMO, equity=Decimal(10_000), peak_equity=Decimal(10_000)
            ),
            gate=gate,
            wal=ModeWAL(tmp_path / "m.json"),
            thresholds=thresholds(),
            max_dispersion=0.10,
        )
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.halted
        assert svc.runtime.kill_switch_active

    async def test_unavailable_broker_does_not_crash_the_cycle(self, tmp_path: Path) -> None:
        class Down(ReplayBroker):
            async def place(self, order):  # type: ignore[no-untyped-def]
                msg = "terminal not answering"
                raise BrokerUnavailableError(msg)

        broker = Down(default_costs=ReplayCosts(spread_points=Decimal("0.30")))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()
        gate = ReconciliationGate()
        gate.record(await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="t"))
        svc = DeskService(
            broker=broker,
            bus=FakeBus(),
            mandate=mandate(),
            runtime=DeskRuntime(
                mode=ExecutionMode.DEMO, equity=Decimal(10_000), peak_equity=Decimal(10_000)
            ),
            gate=gate,
            wal=ModeWAL(tmp_path / "m.json"),
            thresholds=thresholds(),
            max_dispersion=0.10,
        )
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert not out.traded
        assert "unavailable" in out.detail


class TestKillSwitch:
    async def test_kill_flattens_and_drops_to_shadow(self, tmp_path: Path) -> None:
        svc, _, _, runtime = await build(tmp_path)
        await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        await svc.kill("operator pressed the button")

        assert runtime.kill_switch_active
        assert runtime.mode is ExecutionMode.SHADOW
        assert ModeWAL(tmp_path / "mode.json").read() is ExecutionMode.SHADOW

    async def test_there_is_no_automatic_recovery(self, tmp_path: Path) -> None:
        """A system that un-kills itself has a kill switch that means nothing."""
        svc, _, _, runtime = await build(tmp_path)
        await svc.kill("test")
        for _ in range(3):
            out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
            assert out.halted
        assert runtime.kill_switch_active

    async def test_rearm_requires_an_identity(self, tmp_path: Path) -> None:
        svc, _, _, _ = await build(tmp_path)
        await svc.kill("test")
        with pytest.raises(ValueError, match="identity"):
            svc.rearm("")
        svc.rearm("dan")
        assert not svc.runtime.kill_switch_active


class TestDemotionTriggers:
    def _obs(self, **over: object) -> DeskObservation:
        base: dict[str, object] = {
            "realised_pnl_today": Decimal(0),
            "equity": Decimal(10_000),
            "peak_equity": Decimal(10_000),
            "recent_slippage_bps": (),
            "orders_attempted": 0,
            "orders_rejected": 0,
            "forecast_age_seconds": 10.0,
            "bridge_staleness_seconds": 1.0,
        }
        base.update(over)
        return DeskObservation(**base)  # type: ignore[arg-type]

    def test_clean_desk_has_no_trigger(self) -> None:
        assert evaluate(self._obs(), thresholds()) is None

    def test_daily_loss_cap(self) -> None:
        assert (
            evaluate(self._obs(realised_pnl_today=Decimal(-200)), thresholds())
            is DemotionTrigger.DAILY_LOSS_CAP
        )

    def test_drawdown_ceiling(self) -> None:
        assert (
            evaluate(self._obs(equity=Decimal(9200), peak_equity=Decimal(10_000)), thresholds())
            is DemotionTrigger.DRAWDOWN_CEILING
        )

    def test_slippage_needs_a_full_window_before_it_fires(self) -> None:
        """Three bad fills is noise. Twenty is a pattern."""
        assert evaluate(self._obs(recent_slippage_bps=(20.0, 20.0, 20.0)), thresholds()) is None
        assert (
            evaluate(self._obs(recent_slippage_bps=tuple([20.0] * 20)), thresholds())
            is DemotionTrigger.SLIPPAGE_2X_BASELINE
        )

    def test_reject_rate_needs_a_sample_before_it_fires(self) -> None:
        assert evaluate(self._obs(orders_attempted=3, orders_rejected=3), thresholds()) is None
        assert (
            evaluate(self._obs(orders_attempted=20, orders_rejected=5), thresholds())
            is DemotionTrigger.BROKER_REJECT_RATE
        )

    def test_forecast_staleness(self) -> None:
        assert (
            evaluate(self._obs(forecast_age_seconds=901.0), thresholds())
            is DemotionTrigger.FORECAST_STALENESS
        )

    def test_bridge_staleness(self) -> None:
        assert (
            evaluate(self._obs(bridge_staleness_seconds=999.0), thresholds())
            is DemotionTrigger.BRIDGE_STALENESS
        )

    def test_the_most_serious_trigger_wins(self) -> None:
        """One reason, not a list. An operator woken at 3am needs a cause."""
        assert (
            evaluate(
                self._obs(realised_pnl_today=Decimal(-500), forecast_age_seconds=99999.0),
                thresholds(),
            )
            is DemotionTrigger.DAILY_LOSS_CAP
        )


class TestModeWAL:
    def test_survives_a_restart(self, tmp_path: Path) -> None:
        wal = ModeWAL(tmp_path / "m.json")
        wal.write(ExecutionMode.PAPER, trigger=DemotionTrigger.DAILY_LOSS_CAP)
        assert ModeWAL(tmp_path / "m.json").read() is ExecutionMode.PAPER

    def test_absent_wal_reads_as_unknown(self, tmp_path: Path) -> None:
        assert ModeWAL(tmp_path / "nope.json").read() is None

    def test_corrupt_wal_does_not_crash_but_is_not_trusted(self, tmp_path: Path) -> None:
        p = tmp_path / "m.json"
        p.write_text("{not json at all")
        assert ModeWAL(p).read() is None

    def test_more_restrictive_wins_local_lower(self, tmp_path: Path) -> None:
        """Resolving too restrictively costs a promotion cycle. Resolving too
        permissively costs money. The errors are not symmetric."""
        wal = ModeWAL(tmp_path / "m.json")
        wal.write(ExecutionMode.PAPER)
        assert wal.reconcile_with(ExecutionMode.LIVE) is ExecutionMode.PAPER

    def test_more_restrictive_wins_remote_lower(self, tmp_path: Path) -> None:
        wal = ModeWAL(tmp_path / "m.json")
        wal.write(ExecutionMode.LIVE)
        assert wal.reconcile_with(ExecutionMode.DEMO) is ExecutionMode.DEMO

    def test_both_unknown_falls_to_shadow(self, tmp_path: Path) -> None:
        assert ModeWAL(tmp_path / "m.json").reconcile_with(None) is ExecutionMode.SHADOW


class TestDemotionInTheLoop:
    async def test_a_loss_cap_breach_demotes_one_level(self, tmp_path: Path) -> None:
        svc, _, _, runtime = await build(
            tmp_path, runtime_over={"realised_pnl_today": Decimal(-250)}
        )
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        # L3 rejects on the same breach, and demotion still fires afterwards.
        assert out.rejected is RejectReason.DAILY_LOSS_CAP_REACHED or out.demoted_to

    async def test_demotion_writes_the_wal_before_anything_else(self, tmp_path: Path) -> None:
        svc, _, _, runtime = await build(tmp_path)
        runtime.realised_pnl_today = Decimal(-500)
        await svc._maybe_demote(10.0, 1.0, "trace")  # noqa: SLF001
        assert ModeWAL(tmp_path / "mode.json").read() is ExecutionMode.PAPER

    async def test_two_demotions_in_a_day_drop_to_paper(self, tmp_path: Path) -> None:
        svc, _, _, runtime = await build(tmp_path, mode=ExecutionMode.LIVE)
        runtime.realised_pnl_today = Decimal(-500)
        await svc._maybe_demote(10.0, 1.0, "t1")  # noqa: SLF001
        await svc._maybe_demote(10.0, 1.0, "t2")  # noqa: SLF001
        assert runtime.mode is ExecutionMode.PAPER


class TestReconciliation:
    async def test_a_clean_desk_reconciles(self, tmp_path: Path) -> None:
        broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()
        r = await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="start")
        assert r.matched
        assert not r.signals_held

    async def test_a_position_we_do_not_know_about_is_a_mismatch(self, tmp_path: Path) -> None:
        broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()

        from danos_contracts import OrderType
        from danos_contracts.events import OrderIntent, OrderValidated

        intent = OrderIntent(
            symbol="XAUUSD",
            asset_class=AssetClass.METAL,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            volume=Decimal("0.10"),
            stop_loss=Decimal(3340),
            take_profit=Decimal(3380),
            mode=ExecutionMode.DEMO,
            strategy="t",
            confidence=0.8,
        )
        await broker.place(OrderValidated(intent=intent, mandate_version=1, checks_passed=[]))

        r = await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="orphan_exit")
        assert not r.matched
        assert any("UNKNOWN POSITION" in d for d in r.discrepancies)
        assert r.signals_held

    async def test_a_position_that_vanished_is_a_mismatch(self, tmp_path: Path) -> None:
        broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()
        r = await reconcile(
            broker, DeskBelief(positions=("ghost-1",), balance=None), trigger="orphan_exit"
        )
        assert not r.matched
        assert any("POSITION GONE" in d for d in r.discrepancies)

    async def test_balance_drift_beyond_tolerance_is_a_mismatch(self) -> None:
        broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()
        r = await reconcile(
            broker, DeskBelief(positions=(), balance=Decimal(9_000)), trigger="start"
        )
        assert not r.matched
        assert any("BALANCE DRIFT" in d for d in r.discrepancies)

    async def test_small_drift_is_tolerated(self) -> None:
        broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        broker.load_tape("XAUUSD", bars())
        await broker.connect()
        r = await reconcile(
            broker, DeskBelief(positions=(), balance=Decimal("9999.90")), trigger="start"
        )
        assert r.matched, "rounding and swap must not hold every signal"


class TestReconciliationGate:
    def test_starts_CLOSED(self) -> None:
        """'We just started up' is not evidence that our picture is current."""
        assert not ReconciliationGate().is_open

    def test_acknowledgement_requires_a_name(self) -> None:
        g = ReconciliationGate()
        from danos_desk.reconcile import ReconciliationResult

        g.record(
            ReconciliationResult(
                trigger="t",
                matched=False,
                broker_positions=1,
                danos_positions=0,
                broker_balance=Decimal(1),
                danos_balance=None,
                discrepancies=["x"],
            )
        )
        with pytest.raises(ValueError, match="owner"):
            g.acknowledge("")
        g.acknowledge("dan")
        assert g.is_open

    def test_cannot_acknowledge_before_reconciling(self) -> None:
        with pytest.raises(ValueError, match="nothing to acknowledge"):
            ReconciliationGate().acknowledge("dan")


class TestExposureComesFromTheBroker:
    """The desk used to keep its own open-position counter, incremented on every
    fill and decremented nowhere.

    Once it hit the mandate's cap, every later order was refused with
    EXPOSURE_CAP_REACHED forever - including after every position had closed -
    while the desk reported a perfectly healthy state. A backtest found it at
    exactly 3 trades against a 3-position cap, then 880 straight rejections.

    Exposure is now READ from the broker at decision time. A count the desk
    maintains is a belief; the broker is the only thing that knows.
    """

    async def test_a_closed_position_frees_its_slot(self, tmp_path: Path) -> None:
        svc, broker, _, _ = await build(tmp_path)

        for i in range(3):  # the mandate's cap
            out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
            assert out.traded, f"fill {i + 1} refused: {out.detail}"

        blocked = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert not blocked.traded, "three genuinely open positions must block a fourth"

        for pos in await broker.positions():
            broker.close_position(pos.ticket)

        # The desk holds no counter to update, so this is the whole point:
        # it has to NOTICE that the broker is flat.
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert out.traded, f"the slot never came back: {out.detail}"

    async def test_a_position_opened_elsewhere_still_counts(self, tmp_path: Path) -> None:
        """A counter of OUR fills cannot see a position opened by hand, by a
        recovery, or by a second process - and the mandate would then authorise
        exposure that already exists."""
        svc, broker, _, runtime = await build(tmp_path)

        for _ in range(3):
            assert (await svc.handle(consensus(), **DEFAULTS)).traded  # type: ignore[arg-type]

        # Refuse the next one; that read is what syncs the runtime.
        await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert runtime.open_positions == len(await broker.positions()) == 3

    async def test_a_broker_read_failure_does_not_widen_the_cap(self, tmp_path: Path) -> None:
        """An unknown exposure must read as at-least-what-we-last-saw. Zero is
        the value that lets everything through."""
        svc, broker, _, runtime = await build(tmp_path)
        for _ in range(3):
            await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]
        assert runtime.open_positions == 3

        async def boom() -> list[object]:
            msg = "bridge down"
            raise RuntimeError(msg)

        broker.positions = boom  # type: ignore[assignment,method-assign]
        out = await svc.handle(consensus(), **DEFAULTS)  # type: ignore[arg-type]

        assert runtime.open_positions == 3, "a failed read must not reset the count"
        assert not out.traded, "and the cap must still bind"
