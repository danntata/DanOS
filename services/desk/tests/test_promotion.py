"""Promotion gates.

The property under test: NOTHING here can promote on its own. Every path to a
higher mode goes through a named human, and the gate refuses by default.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from danos_contracts import ExecutionMode
from danos_desk.promotion import (
    CROSSING_INTO_REAL_MONEY,
    PromotionAssessment,
    PromotionCriteria,
    PromotionEvidence,
    PromotionRefused,
    assess,
    confirm_promotion,
    criteria_for,
    next_mode,
)


def passing(**over: object) -> PromotionEvidence:
    """Evidence that clears the gate FOR ITS OWN MODE.

    Derived from `criteria_for(mode)` rather than hardcoded, because the gates
    differ per transition now: 100 signals over 7 days out of shadow, 200
    trades over 30 days and 3bps of slippage out of demo. A fixed set of
    numbers would silently stop being "passing" the moment a gate tightened,
    and every test asserting `ready` would start proving the opposite of what
    it says.
    """
    mode = over.get("mode", ExecutionMode.PAPER)
    assert isinstance(mode, ExecutionMode)
    # LIVE is the ceiling and deliberately has no gate - `assess` returns
    # to_mode=None before ever consulting one. Any numbers will do here.
    gate = criteria_for(mode) if next_mode(mode) is not None else PromotionCriteria()

    base: dict[str, object] = {
        "mode": mode,
        "days_observed": gate.required_clean_days + 2,
        "clean_days": gate.required_clean_days,
        "trades": gate.min_trades,
        "signals": gate.min_trades,
        "demotions": 0,
        "kill_switches": 0,
        "staleness_events": 0,
        "net_pnl": Decimal(250),
        "max_drawdown_pct": gate.max_drawdown_pct / 2,
        "sharpe": None if gate.min_sharpe is None else gate.min_sharpe + 0.5,
        "median_slippage_bps": (
            None
            if gate.max_median_slippage_bps is None
            else gate.max_median_slippage_bps / 2
        ),
    }
    base.update(over)
    return PromotionEvidence(**base)  # type: ignore[arg-type]


class TestNothingPromotesItself:
    def test_execution_mode_has_no_promote_method(self) -> None:
        """`.demote()` lives on the enum because demotion is something it does
        to itself. A `.promote()` beside it would make the two look like peers,
        and they are not."""
        assert hasattr(ExecutionMode.PAPER, "demote")
        assert not hasattr(ExecutionMode.PAPER, "promote")

    def test_assess_returns_a_recommendation_not_a_mode(self) -> None:
        result = assess(passing())
        assert isinstance(result, PromotionAssessment)
        assert result.ready
        # Ready means "ready for a human to look at", not "promoted".
        assert "human must confirm" in result.summary()

    def test_promotion_without_a_human_is_refused(self) -> None:
        """The database refuses a promoted row with a null confirmer. This
        refuses it at the call site so the failure is not a constraint
        violation three layers down."""
        result = assess(passing())
        with pytest.raises(PromotionRefused, match="named human"):
            confirm_promotion(result, confirmed_by="   ")

    def test_a_named_human_can_promote_a_passing_assessment(self) -> None:
        result = assess(passing())
        assert confirm_promotion(result, confirmed_by="dan") is ExecutionMode.DEMO

    def test_a_human_cannot_override_a_failing_gate(self) -> None:
        """Confirmation is necessary, not sufficient. A human who wants to
        promote anyway must change the evidence or the criteria, both of which
        leave a trace."""
        result = assess(passing(clean_days=2))
        with pytest.raises(PromotionRefused, match="gate not met"):
            confirm_promotion(result, confirmed_by="dan")


class TestTheGateRefusesByDefault:
    def test_every_unmet_criterion_is_named_not_just_the_first(self) -> None:
        """Short-circuiting would tell an operator to fix one thing, wait ten
        days, and discover the next."""
        result = assess(passing(clean_days=1, trades=3, demotions=2, net_pnl=Decimal(-50)))
        assert not result.ready
        assert len(result.unmet) >= 4

    def test_clean_days_not_calendar_days(self) -> None:
        """A desk that demoted on day 3 and recovered must not claim ten days
        of evidence - that is exactly the run to look at twice."""
        result = assess(passing(days_observed=30, clean_days=5))
        assert not result.ready
        assert any("clean days" in u for u in result.unmet)

    def test_any_kill_switch_is_disqualifying(self) -> None:
        result = assess(passing(kill_switches=1))
        assert not result.ready
        assert any("kill switch" in u for u in result.unmet)

    def test_a_demotion_blocks_by_default(self) -> None:
        result = assess(passing(demotions=1))
        assert not result.ready

    def test_too_few_trades_blocks_even_with_perfect_days(self) -> None:
        result = assess(passing(trades=5))
        assert not result.ready
        assert any("coin flip" in u for u in result.unmet)

    def test_negative_pnl_blocks(self) -> None:
        result = assess(passing(net_pnl=Decimal(-1)))
        assert not result.ready

    def test_excess_drawdown_blocks(self) -> None:
        result = assess(passing(max_drawdown_pct=25.0))
        assert not result.ready


class TestCrossingIntoRealMoney:
    def test_demo_to_micro_live_raises_an_acknowledgement_not_a_failure(self) -> None:
        """An ACKNOWLEDGEMENT, not an unmet criterion. Filed under `unmet` it
        was unsatisfiable - no amount of clean trading removes it - so `ready`
        was permanently false and confirm_promotion refused the step forever.
        The system could not reach real money by any path, which reads as
        caution and is really a gate that does not work."""
        result = assess(passing(mode=ExecutionMode.DEMO))
        assert result.to_mode is ExecutionMode.MICRO_LIVE
        assert result.unmet == []
        assert result.ready is True
        assert CROSSING_INTO_REAL_MONEY in result.acknowledgements

    def test_the_crossing_cannot_be_taken_without_naming_it(self) -> None:
        result = assess(passing(mode=ExecutionMode.DEMO))
        with pytest.raises(PromotionRefused, match="not acknowledged"):
            confirm_promotion(result, confirmed_by="dan")

    def test_naming_it_allows_the_step(self) -> None:
        result = assess(passing(mode=ExecutionMode.DEMO))
        promoted = confirm_promotion(
            result, confirmed_by="dan", acknowledged=[CROSSING_INTO_REAL_MONEY]
        )
        assert promoted is ExecutionMode.MICRO_LIVE

    def test_an_acknowledgement_cannot_rescue_missing_evidence(self) -> None:
        """Acknowledging is not overriding. The two lists do different jobs and
        ticking a box must not substitute for ten clean days."""
        result = assess(passing(mode=ExecutionMode.DEMO, clean_days=1))
        with pytest.raises(PromotionRefused, match="gate not met"):
            confirm_promotion(
                result, confirmed_by="dan", acknowledged=[CROSSING_INTO_REAL_MONEY]
            )

    def test_the_summary_still_shouts_about_it(self) -> None:
        """The operator reads the summary, not the field names."""
        assert "REAL MONEY" in assess(passing(mode=ExecutionMode.DEMO)).summary()

    def test_paper_to_demo_does_not_carry_that_flag(self) -> None:
        result = assess(passing(mode=ExecutionMode.PAPER))
        assert result.to_mode is ExecutionMode.DEMO
        assert result.acknowledgements == []

    def test_micro_live_to_live_does_not_re_flag_it(self) -> None:
        """Already risking real money; the crossing happened one step ago."""
        result = assess(passing(mode=ExecutionMode.MICRO_LIVE))
        assert result.to_mode is ExecutionMode.LIVE
        assert result.acknowledgements == []


class TestTheCeiling:
    def test_live_has_nowhere_to_go(self) -> None:
        assert next_mode(ExecutionMode.LIVE) is None
        result = assess(passing(mode=ExecutionMode.LIVE))
        assert result.to_mode is None
        assert not result.ready
        assert "ceiling" in result.summary()

    def test_confirming_at_the_ceiling_is_refused(self) -> None:
        result = assess(passing(mode=ExecutionMode.LIVE))
        with pytest.raises(PromotionRefused, match="ceiling"):
            confirm_promotion(result, confirmed_by="dan")


class TestEvidenceValidation:
    def test_clean_days_cannot_exceed_observed_days(self) -> None:
        with pytest.raises(ValueError, match="clean_days"):
            passing(days_observed=3, clean_days=10)

    def test_incoherent_criteria_are_refused(self) -> None:
        with pytest.raises(ValueError, match="required_clean_days"):
            PromotionCriteria(required_clean_days=0)
        with pytest.raises(ValueError, match="min_trades"):
            PromotionCriteria(min_trades=0)


class TestTheGateDiffersPerTransition:
    """PRD §499. One flat gate applied to every step is wrong in both
    directions at once: impossible for shadow, which places no orders, and far
    too loose for demo, which is the step that reaches a bank account."""

    def test_shadow_is_judged_on_signals_not_trades(self) -> None:
        """A shadow desk places NO orders. Counting trades there is a gate
        that can never open however well it performs - the same shape of bug
        as filing the real-money crossing under `unmet`."""
        evidence = passing(mode=ExecutionMode.SHADOW, trades=0, signals=120)
        assert assess(evidence).ready is True

    def test_shadow_with_too_few_signals_is_refused(self) -> None:
        result = assess(passing(mode=ExecutionMode.SHADOW, trades=0, signals=40))
        assert not result.ready
        assert any("signals" in u for u in result.unmet)

    def test_demo_needs_far_more_than_paper(self) -> None:
        """200 trades over 30 clean days out of demo, against 200 over 10 out
        of paper. The step into real money is not procedurally identical."""
        assert criteria_for(ExecutionMode.DEMO).required_clean_days == 30
        assert criteria_for(ExecutionMode.DEMO).min_trades == 200
        assert criteria_for(ExecutionMode.DEMO).max_drawdown_pct == 8.0

    def test_the_demo_drawdown_ceiling_is_tighter_than_papers(self) -> None:
        assert (
            criteria_for(ExecutionMode.DEMO).max_drawdown_pct
            < criteria_for(ExecutionMode.PAPER).max_drawdown_pct
        )

    def test_micro_live_allows_slippage_15x_the_demo_baseline(self) -> None:
        demo = criteria_for(ExecutionMode.DEMO).max_median_slippage_bps
        live = criteria_for(ExecutionMode.MICRO_LIVE).max_median_slippage_bps
        assert demo is not None and live is not None
        assert live == pytest.approx(demo * 1.5)

    def test_evidence_that_would_have_passed_the_old_flat_gate_is_refused(self) -> None:
        """30 trades over 10 clean days cleared the single gate this file used
        to have. Against the demo gate it is nowhere near - and that gate was
        the one guarding real money."""
        result = assess(
            passing(mode=ExecutionMode.DEMO, trades=30, clean_days=10, days_observed=12)
        )
        assert not result.ready


class TestUnmeasuredIsNotSatisfied:
    """The single most dangerous shape in this file.

    `if evidence.sharpe is not None and evidence.sharpe < min` reads as caution
    and does the opposite: a Sharpe nobody computed skips the check and the
    gate opens on evidence that does not exist.
    """

    def test_a_required_sharpe_that_was_never_measured_is_unmet(self) -> None:
        result = assess(passing(mode=ExecutionMode.DEMO, sharpe=None))
        assert not result.ready
        assert any("has not been measured" in u for u in result.unmet)

    def test_a_required_slippage_that_was_never_measured_is_unmet(self) -> None:
        result = assess(passing(mode=ExecutionMode.DEMO, median_slippage_bps=None))
        assert not result.ready
        assert any("median slippage is required" in u for u in result.unmet)

    def test_a_criterion_set_to_None_is_genuinely_not_checked(self) -> None:
        """'We do not require a Sharpe here' and 'we require one and have not
        computed it' produce the same None on the evidence side and must give
        opposite answers."""
        gate = PromotionCriteria(min_sharpe=None, max_median_slippage_bps=None)
        result = assess(passing(sharpe=None, median_slippage_bps=None), gate)
        assert result.ready is True

    def test_a_measured_sharpe_below_the_bar_is_unmet(self) -> None:
        result = assess(passing(mode=ExecutionMode.DEMO, sharpe=0.4))
        assert not result.ready
        assert any("0.40 is below" in u for u in result.unmet)

    def test_slippage_over_the_bar_names_the_cost(self) -> None:
        """The venue taking more than the edge assumed is the failure this
        criterion exists for, and the message should say so."""
        result = assess(passing(mode=ExecutionMode.DEMO, median_slippage_bps=9.0))
        assert any("more than the edge assumed" in u for u in result.unmet)
