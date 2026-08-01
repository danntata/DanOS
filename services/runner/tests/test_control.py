"""The operator control plane.

The tests are organised around the one asymmetry the module exists to enforce:
commands that move the system toward safety are applied on arrival, and
commands that move it toward risk are re-validated at the moment they are
applied - because a web page is a photograph of a moment that has passed.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from danos_broker.replay import ReplayBroker, ReplayCosts
from danos_contracts.control import ControlAction, ControlCommand
from danos_contracts.enums import AssetClass, ExecutionMode
from danos_contracts.events import Fill
from danos_contracts.mandate import Mandate, SymbolRule
from danos_data.ports import FakeBus
from danos_desk import DeskRuntime, DeskService, ModeWAL
from danos_desk.demotion import DemotionThresholds
from danos_desk.killfile import KillFile
from danos_desk.promotion import (
    CROSSING_INTO_REAL_MONEY,
    PromotionCriteria,
    PromotionEvidence,
    criteria_for,
)
from danos_desk.reconcile import DeskBelief, ReconciliationGate, reconcile
from danos_runner.control import MIN_DAYS_FOR_SHARPE, ControlLoop, _sharpe

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


@dataclass
class FakeDrain:
    """Stands in for Postgres. Records everything, invents nothing."""

    queue: list[ControlCommand] = field(default_factory=list)
    completed: list[tuple[int, bool, str]] = field(default_factory=list)
    published: list[dict[str, object]] = field(default_factory=list)
    evidence_value: PromotionEvidence | None = None
    fail_claim: bool = False

    async def claim(self) -> list[ControlCommand]:
        if self.fail_claim:
            msg = "database is down"
            raise RuntimeError(msg)
        taken, self.queue = self.queue, []
        return taken

    async def complete(self, command_id: int, *, applied: bool, detail: str) -> None:
        self.completed.append((command_id, applied, detail))

    async def evidence(self, mode: ExecutionMode) -> PromotionEvidence:
        return self.evidence_value or PromotionEvidence(
            mode=mode,
            days_observed=0,
            clean_days=0,
            trades=0,
            demotions=0,
            kill_switches=0,
            staleness_events=0,
            net_pnl=Decimal(0),
            max_drawdown_pct=0.0,
        )

    async def publish_assessment(self, **kw: object) -> None:
        self.published.append(kw)


def clean_evidence(mode: ExecutionMode) -> PromotionEvidence:
    """Evidence that clears the gate FOR THIS TRANSITION.

    Derived from `criteria_for(mode)`, not hardcoded. The gates differ per
    step now - 200 trades over 30 clean days plus a Sharpe and a slippage
    median out of demo - and a fixed set of numbers would silently stop being
    "clean" the moment a gate tightened, leaving these tests asserting that a
    promotion succeeds while actually proving it was refused.
    """
    gate = criteria_for(mode)
    return PromotionEvidence(
        mode=mode,
        days_observed=gate.required_clean_days + 5,
        clean_days=gate.required_clean_days,
        trades=gate.min_trades,
        signals=gate.min_trades,
        demotions=0,
        kill_switches=0,
        staleness_events=0,
        net_pnl=Decimal(500),
        max_drawdown_pct=gate.max_drawdown_pct / 4,
        sharpe=None if gate.min_sharpe is None else gate.min_sharpe + 0.5,
        median_slippage_bps=(
            None
            if gate.max_median_slippage_bps is None
            else gate.max_median_slippage_bps / 2
        ),
    )


async def build_desk(
    tmp_path: Path, *, mode: ExecutionMode = ExecutionMode.DEMO, killed: bool = False
) -> DeskService:
    broker = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal("0.30")))
    await broker.connect()
    gate = ReconciliationGate()
    gate.record(await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="test"))
    runtime = DeskRuntime(
        mode=mode, equity=Decimal(10_000), peak_equity=Decimal(10_000)
    )
    runtime.kill_switch_active = killed
    return DeskService(
        broker=broker,
        bus=FakeBus(),
        mandate=Mandate(
            version=1,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            symbols=[
                SymbolRule(
                    symbol="XAUUSD",
                    asset_class=AssetClass.METAL,
                    max_volume=Decimal("0.50"),
                )
            ],
            max_risk_pct_per_trade=2.0,
            daily_loss_cap=Decimal(200),
            max_open_exposure=Decimal(5000),
            max_open_positions=3,
            max_orders_per_hour=10,
            drawdown_ceiling_pct=8.0,
        ),
        runtime=runtime,
        gate=gate,
        wal=ModeWAL(tmp_path / "mode.json"),
        thresholds=DemotionThresholds(
            daily_loss_cap=Decimal(200),
            drawdown_ceiling_pct=8.0,
            slippage_baseline_bps=3.0,
            max_forecast_age_seconds=900.0,
        ),
        max_dispersion=0.10,
        killfile=KillFile(tmp_path / "KILL"),
    )


def _count_flattens(desk: DeskService) -> Callable[[], int]:
    """Wrap the desk's broker so a test can assert the book was ACTUALLY
    flattened, not merely that the command reported success."""
    broker = desk._broker  # noqa: SLF001 - a test spying on a private collaborator
    calls = 0
    original = broker.flatten_all

    async def counting() -> list[Fill]:
        nonlocal calls
        calls += 1
        return await original()

    broker.flatten_all = counting  # type: ignore[method-assign]
    return lambda: calls


def command(action: ControlAction, **kw: object) -> ControlCommand:
    base: dict[str, object] = {"requested_by": "dan", "reason": "test", "id": 1}
    base.update(kw)
    return ControlCommand(action=action, **base)  # type: ignore[arg-type]


class TestTowardSafetyIsUnconditional:
    async def test_kill_flattens_and_drops_to_shadow(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path)
        drain = FakeDrain(queue=[command(ControlAction.KILL)])
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.kill_switch_active is True
        assert desk.runtime.mode is ExecutionMode.SHADOW
        assert drain.completed[0][1] is True

    async def test_killing_an_already_killed_desk_FLATTENS_AGAIN(
        self, tmp_path: Path
    ) -> None:
        """Not merely 'succeeds' - it must actually flatten.

        The tempting optimisation is to notice the desk is already killed and
        return early. That is wrong whenever the first flatten did not fully
        take: a partial fill, a broker that reconnected, a position opened by
        something else. The second press is the operator saying "I do not
        believe you", and returning "already killed" without touching the book
        is precisely the answer they must not get.

        Asserting on the outcome alone missed this - a short-circuit still
        reports success. The assertion has to be on the ACTION."""
        desk = await build_desk(tmp_path, killed=True)
        flattens = _count_flattens(desk)
        drain = FakeDrain(queue=[command(ControlAction.KILL)])
        await ControlLoop(desk, drain).drain_once()

        assert flattens() == 1
        assert drain.completed[0][1] is True
        assert desk.runtime.kill_switch_active is True

    async def test_two_kills_flatten_twice(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path)
        flattens = _count_flattens(desk)
        drain = FakeDrain(queue=[command(ControlAction.KILL, id=1)])
        loop = ControlLoop(desk, drain)
        await loop.drain_once()
        drain.queue = [command(ControlAction.KILL, id=2)]
        await loop.drain_once()

        assert flattens() == 2

    async def test_kill_needs_no_evidence_and_no_freshness(self, tmp_path: Path) -> None:
        """A stale kill is still obeyed. The cost of an unnecessary kill is a
        flat book; the cost of a refused one is not bounded by anything."""
        desk = await build_desk(tmp_path)
        drain = FakeDrain(
            queue=[command(ControlAction.KILL, requested_at=T0 - timedelta(days=3))]
        )
        await ControlLoop(desk, drain).drain_once()
        assert desk.runtime.kill_switch_active is True

    async def test_demote_steps_down_immediately(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(queue=[command(ControlAction.DEMOTE)])
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.PAPER
        assert drain.completed[0][1] is True

    async def test_demote_at_the_floor_says_so_rather_than_failing(
        self, tmp_path: Path
    ) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.SHADOW)
        drain = FakeDrain(queue=[command(ControlAction.DEMOTE)])
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.SHADOW
        assert drain.completed[0][1] is True
        assert "floor" in drain.completed[0][2]

    async def test_demote_survives_a_killed_desk(self, tmp_path: Path) -> None:
        """Safety-direction commands do not check whether the desk is killed.
        Requiring a re-arm before you can demote would mean the only way to
        make a killed desk safer is to make it more dangerous first."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO, killed=True)
        drain = FakeDrain(queue=[command(ControlAction.DEMOTE)])
        await ControlLoop(desk, drain).drain_once()
        assert desk.runtime.mode is ExecutionMode.PAPER


class TestTowardRiskIsRevalidated:
    async def test_promote_is_refused_when_the_page_was_stale(self, tmp_path: Path) -> None:
        """The operator authorised 'demo -> micro_live'. By the time it applied
        the desk was already at micro_live, so applying it now would take a
        step nobody agreed to."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.MICRO_LIVE)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.MICRO_LIVE)
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.MICRO_LIVE
        assert drain.completed[0][1] is False
        assert "stale" in drain.completed[0][2]

    async def test_promote_is_refused_when_the_desk_has_been_demoted_under_it(
        self, tmp_path: Path
    ) -> None:
        """Authorised for demo -> micro_live; the desk fell to paper in the
        meantime. The next step from paper is demo, which is not what was
        signed for."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.PAPER)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.PAPER)
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.PAPER
        assert drain.completed[0][1] is False

    async def test_promote_is_refused_on_a_killed_desk(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO, killed=True)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.DEMO
        assert "killed" in drain.completed[0][2]

    async def test_promote_is_refused_when_the_evidence_does_not_support_it(
        self, tmp_path: Path
    ) -> None:
        """THE POINT OF RE-VALIDATING. The page said ready; the evidence now
        says otherwise, and the gate runs here, not in the browser."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = PromotionEvidence(
            mode=ExecutionMode.DEMO,
            days_observed=2,
            clean_days=1,
            trades=3,
            demotions=1,
            kill_switches=0,
            staleness_events=0,
            net_pnl=Decimal(-40),
            max_drawdown_pct=14.0,
        )
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.DEMO
        assert drain.completed[0][1] is False

    async def test_crossing_into_real_money_is_refused_unless_named(
        self, tmp_path: Path
    ) -> None:
        """The evidence is perfect and the step is still refused. Crossing from
        simulated to real capital is an acknowledgement the HUMAN makes, and a
        command that does not carry it has not made it."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.DEMO
        assert "not acknowledged" in drain.completed[0][2]

    async def test_a_supported_promotion_is_applied(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[
                command(
                    ControlAction.PROMOTE,
                    target_mode=ExecutionMode.MICRO_LIVE,
                    acknowledged=(CROSSING_INTO_REAL_MONEY,),
                )
            ]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.MICRO_LIVE
        assert drain.completed[0][1] is True
        assert "dan" in drain.completed[0][2]

    async def test_the_promotion_is_recorded_against_a_named_human(
        self, tmp_path: Path
    ) -> None:
        """confirm_promotion refuses an unsigned promotion, and the loop calls
        it rather than reading assessment.ready - so there is ONE gate."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[
                command(
                    ControlAction.PROMOTE,
                    target_mode=ExecutionMode.MICRO_LIVE,
                    requested_by="dan@example.com",
                    acknowledged=(CROSSING_INTO_REAL_MONEY,),
                )
            ]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain).drain_once()
        assert "dan@example.com" in drain.completed[0][2]

    async def test_rearm_is_refused_when_nothing_is_killed(self, tmp_path: Path) -> None:
        """Otherwise 'rearm' on a healthy desk reports success and the operator
        learns that the button means nothing."""
        desk = await build_desk(tmp_path)
        drain = FakeDrain(queue=[command(ControlAction.REARM)])
        await ControlLoop(desk, drain).drain_once()
        assert drain.completed[0][1] is False

    async def test_rearm_clears_the_kill_but_not_the_mode(self, tmp_path: Path) -> None:
        """A kill drops to shadow. Re-arming lets the desk work again; it does
        NOT hand back the mode it had, which has to be earned."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.SHADOW, killed=True)
        drain = FakeDrain(queue=[command(ControlAction.REARM)])
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.kill_switch_active is False
        assert desk.runtime.mode is ExecutionMode.SHADOW


class TestTheLoopSurvives:
    async def test_a_database_failure_does_not_end_the_loop(self, tmp_path: Path) -> None:
        """A control loop that exits on an exception is a kill switch that
        stops working the first time the database hiccups."""
        desk = await build_desk(tmp_path)
        drain = FakeDrain(fail_claim=True)
        loop = ControlLoop(desk, drain, drain_seconds=0)
        stats = await loop.run(max_passes=3)

        assert stats.last_error is not None
        assert "database is down" in stats.last_error

    async def test_the_loop_stops_when_asked(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path)
        loop = ControlLoop(desk, FakeDrain(), drain_seconds=0)
        loop.request_stop()
        assert (await loop.run()).claimed == 0

    async def test_one_bad_command_does_not_block_the_next(self, tmp_path: Path) -> None:
        """A refused promotion must not leave a kill behind it unclaimed."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[
                command(ControlAction.REARM, id=1),  # refused: nothing is killed
                command(ControlAction.KILL, id=2),
            ]
        )
        await ControlLoop(desk, drain).drain_once()

        assert [c[1] for c in drain.completed] == [False, True]
        assert desk.runtime.kill_switch_active is True


class TestAssessmentPublishing:
    async def test_it_publishes_the_desks_own_judgement(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain()
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        assert drain.published[0]["ready"] is True
        assert drain.published[0]["to_mode"] is ExecutionMode.MICRO_LIVE

    async def test_ready_is_false_whenever_anything_is_unmet(self, tmp_path: Path) -> None:
        """The table has a CHECK that ready implies no unmet criteria. Two
        independently-computed fields is how that constraint gets violated -
        and a green promote button next to a list of failures is how an
        operator gets talked into a promotion the gate refused."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain()
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        published = drain.published[0]
        assert published["unmet"]
        assert published["ready"] is False

    async def test_the_acknowledgements_are_published_for_the_page_to_ask_for(
        self, tmp_path: Path
    ) -> None:
        """The page cannot invent the checkbox; the desk tells it which one to
        show, and the operator's tick is what comes back."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain()
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()
        assert drain.published[0]["acks"] == [CROSSING_INTO_REAL_MONEY]

    async def test_the_kill_state_travels_with_the_assessment(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, killed=True)
        drain = FakeDrain()
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()
        assert drain.published[0]["killed"] is True

    async def test_a_desk_halted_by_the_kill_FILE_also_reports_killed(
        self, tmp_path: Path
    ) -> None:
        """The desk halts on either switch, so the page must report either. A
        file-halted desk rendering "armed" leaves an operator wondering why a
        live-looking desk has taken no trades all day."""
        desk = await build_desk(tmp_path)
        (tmp_path / "KILL").write_text("manual halt")
        drain = FakeDrain()
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        assert drain.published[0]["killed"] is True
        assert "manual halt" in str(drain.published[0]["kill_reason"])

    async def test_pnl_is_published_as_a_string(self, tmp_path: Path) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain()
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        evidence = drain.published[0]["evidence"]
        assert isinstance(evidence, dict)
        assert evidence["net_pnl"] == "500"

    async def test_it_does_not_republish_inside_the_cadence(self, tmp_path: Path) -> None:
        """A multi-day judgement recomputed every five seconds is several
        aggregate queries a minute to watch a number that moves in days."""
        desk = await build_desk(tmp_path)
        drain = FakeDrain()
        now = T0
        loop = ControlLoop(desk, drain, assess_seconds=300, clock=lambda: now)

        assert await loop.maybe_assess() is True
        assert await loop.maybe_assess() is False

        now = T0 + timedelta(seconds=301)
        assert await loop.maybe_assess() is True
        assert len(drain.published) == 2


class TestCommandValidation:
    def test_a_command_needs_a_named_human_even_to_kill(self) -> None:
        """The kill is never refused for want of a name - but 'who stopped the
        desk at 3am' is the first question afterwards, and the command log is
        the only place it can be answered."""
        with pytest.raises(ValueError, match="requested_by"):
            ControlCommand(action=ControlAction.KILL, requested_by="  ", reason="x")

    def test_a_command_needs_a_reason(self) -> None:
        with pytest.raises(ValueError, match="reason"):
            ControlCommand(action=ControlAction.KILL, requested_by="dan", reason="")

    def test_promote_must_name_its_target(self) -> None:
        """Without a target, 'promote' means 'one step up from wherever you
        are' - a different instruction if a demotion lands in between."""
        with pytest.raises(ValueError, match="target mode"):
            ControlCommand(action=ControlAction.PROMOTE, requested_by="dan", reason="ready")

    def test_direction_is_a_property_of_the_action(self) -> None:
        assert command(ControlAction.KILL).toward_safety is True
        assert command(ControlAction.DEMOTE).toward_safety is True
        assert command(ControlAction.REARM).needs_revalidation is True
        assert (
            command(ControlAction.PROMOTE, target_mode=ExecutionMode.LIVE).needs_revalidation
            is True
        )


class TestCriteriaAreNotWidenedByTheCaller:
    async def test_the_loop_uses_the_criteria_it_was_given(self, tmp_path: Path) -> None:
        """A command cannot carry its own criteria. If it could, the widest
        gate in the system would be whatever the web form last posted."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.MICRO_LIVE)]
        )
        drain.evidence_value = PromotionEvidence(
            mode=ExecutionMode.DEMO,
            days_observed=5,
            clean_days=5,
            trades=40,
            demotions=0,
            kill_switches=0,
            staleness_events=0,
            net_pnl=Decimal(10),
            max_drawdown_pct=1.0,
        )
        strict = ControlLoop(desk, drain, criteria=PromotionCriteria(required_clean_days=14))
        await strict.drain_once()

        assert desk.runtime.mode is ExecutionMode.DEMO
        assert drain.completed[0][1] is False


class TestTheLoopUsesThePerTransitionGate:
    async def test_the_paper_gate_does_not_open_the_demo_step(
        self, tmp_path: Path
    ) -> None:
        """Regression on a live bug: ControlLoop defaulted `_criteria` to a
        flat PromotionCriteria(), which overrode the per-transition table for
        every command. The demo -> micro_live gate quietly became the paper
        gate - looser drawdown, no slippage requirement, a third of the days -
        on the one step that reaches a bank account."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain(
            queue=[
                command(
                    ControlAction.PROMOTE,
                    target_mode=ExecutionMode.MICRO_LIVE,
                    acknowledged=(CROSSING_INTO_REAL_MONEY,),
                )
            ]
        )
        # Clears PAPER's gate (10 days, 200 trades, DD<=10, no slippage bar)
        # and fails DEMO's (30 days, slippage required).
        drain.evidence_value = clean_evidence(ExecutionMode.PAPER)
        drain.evidence_value = PromotionEvidence(
            mode=ExecutionMode.DEMO,
            days_observed=12,
            clean_days=10,
            trades=200,
            demotions=0,
            kill_switches=0,
            staleness_events=0,
            net_pnl=Decimal(500),
            max_drawdown_pct=9.0,
            sharpe=1.5,
            median_slippage_bps=None,
        )
        await ControlLoop(desk, drain).drain_once()

        assert desk.runtime.mode is ExecutionMode.DEMO
        assert drain.completed[0][1] is False

    async def test_an_explicit_criteria_still_overrides(self, tmp_path: Path) -> None:
        """The table is the default, not a cage - a test or a deliberately
        stricter deployment can still pass its own."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.PAPER)
        drain = FakeDrain(
            queue=[command(ControlAction.PROMOTE, target_mode=ExecutionMode.DEMO)]
        )
        drain.evidence_value = clean_evidence(ExecutionMode.PAPER)
        strict = ControlLoop(desk, drain, criteria=PromotionCriteria(required_clean_days=999))
        await strict.drain_once()

        assert desk.runtime.mode is ExecutionMode.PAPER
        assert drain.completed[0][1] is False


class TestSharpeRefusesToGuess:
    """`_sharpe` had no direct test, and a mutation returning 0.0 instead of
    None survived the whole suite.

    It survives the GATE because 0.0 fails any min_sharpe anyway. It does not
    survive contact with an operator: the value is published into
    desk_assessment and rendered on the admin page, where "Sharpe 0.00" reads
    as "measured, and there is no edge" when the truth is "three days of
    history, nothing measured at all". Those lead to opposite decisions.
    """

    def test_no_returns_at_all_is_none(self) -> None:
        assert _sharpe(None) is None
        assert _sharpe([]) is None

    def test_too_few_days_is_none_not_zero(self) -> None:
        """NOT 0.0. A standard deviation over four days is an accident of
        which four days you looked at."""
        assert _sharpe([0.01] * 4) is None

    def test_the_threshold_is_where_it_says_it_is(self) -> None:
        assert _sharpe([0.01, -0.005] * (MIN_DAYS_FOR_SHARPE // 2 - 1)) is None
        enough = [0.01, -0.005] * MIN_DAYS_FOR_SHARPE
        assert _sharpe(enough) is not None

    def test_a_flat_account_is_none_not_infinity(self) -> None:
        """Zero variance means nothing moved. Dividing by it would produce an
        infinite Sharpe on the most obviously un-promotable desk there is."""
        assert _sharpe([0.0] * 30) is None

    def test_it_annualises(self) -> None:
        """A daily Sharpe compared against a threshold written for an
        annualised one is off by a factor of ~16."""
        daily = [0.01, 0.02, 0.005, -0.004] * 10
        mean = statistics.fmean(daily)
        expected = (mean / statistics.stdev(daily)) * math.sqrt(252)
        assert _sharpe(daily) == pytest.approx(expected)

    def test_a_losing_desk_gets_a_negative_sharpe(self) -> None:
        result = _sharpe([-0.01, -0.02, -0.005, -0.004] * 10)
        assert result is not None
        assert result < 0

    def test_nulls_inside_the_series_are_skipped_not_treated_as_zero(self) -> None:
        """A day with no equity samples is a gap, not a flat day. Coercing it
        to 0.0 would understate the volatility and overstate the Sharpe."""
        with_gaps = [0.01, None, 0.02, None] * 15
        clean = [0.01, 0.02] * 15
        assert _sharpe(with_gaps) == pytest.approx(_sharpe(clean))  # type: ignore[arg-type]

    async def test_the_published_evidence_carries_every_gated_field(
        self, tmp_path: Path
    ) -> None:
        """A field the gate checks and the page cannot show is a criterion the
        operator argues with. Shadow is gated on SIGNALS; demo on Sharpe and
        median slippage. All three were missing from the published JSON while
        the gate was already using them."""
        desk = await build_desk(tmp_path, mode=ExecutionMode.DEMO)
        drain = FakeDrain()
        drain.evidence_value = clean_evidence(ExecutionMode.DEMO)
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        evidence = drain.published[0]["evidence"]
        assert isinstance(evidence, dict)
        for gated in ("signals", "sharpe", "median_slippage_bps", "trades", "clean_days"):
            assert gated in evidence, gated

    async def test_an_unmeasured_sharpe_is_published_as_null_not_zero(
        self, tmp_path: Path
    ) -> None:
        desk = await build_desk(tmp_path, mode=ExecutionMode.SHADOW)
        drain = FakeDrain()
        await ControlLoop(desk, drain, clock=lambda: T0).maybe_assess()

        evidence = drain.published[0]["evidence"]
        assert isinstance(evidence, dict)
        assert evidence["sharpe"] is None
