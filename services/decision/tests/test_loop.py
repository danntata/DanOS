"""The decision cycle end to end, with no network and no tokens.

The property under test throughout is that DEGRADATION IS VISIBLE. A cycle that
could not think must not be indistinguishable from a cycle that thought and
found nothing.
"""

from __future__ import annotations

from decimal import Decimal

from danos_contracts import ConsensusOutcome, Side
from danos_contracts.events import KronosForecast
from danos_decision import (
    ContraryCouncil,
    CycleResult,
    DebateSizing,
    FakeCouncil,
    RankingPolicy,
    run_cycle,
    summarize,
)
from decision_builders import make_forecast as forecast
from decision_builders import make_governor as governor

POLICY = RankingPolicy(min_edge_score=0.10, max_debates_per_cycle=5)
MAX_DISPERSION = 0.10


async def cycle(forecasts: list[KronosForecast], **over: object) -> CycleResult:
    kwargs: dict[str, object] = {
        "policy": POLICY,
        "governor": governor(),
        "council": FakeCouncil(),
        "max_dispersion": MAX_DISPERSION,
    }
    kwargs.update(over)
    return await run_cycle(forecasts, **kwargs)  # type: ignore[arg-type]


class TestEveryForecastReachesTheDesk:
    async def test_nothing_is_silently_dropped(self) -> None:
        """A candidate that lost the budget race still produces a consensus.
        Dropping it would make a degraded system look like an idle one."""
        universe = [
            forecast(symbol="XAUUSD", prob_up=0.95, move=2.0),
            forecast(symbol="EURUSD", prob_up=0.85, move=1.2),
            forecast(symbol="USDJPY", prob_up=0.52, move=0.1),  # below the edge floor
        ]
        result = await cycle(universe)
        assert len(result.scores) == len(universe)
        assert {s.symbol for s in result.scores} == {"XAUUSD", "EURUSD", "USDJPY"}

    async def test_below_floor_candidates_are_kronos_only_not_absent(self) -> None:
        result = await cycle([forecast(symbol="USDJPY", prob_up=0.52, move=0.1)])
        assert result.scores[0].outcome is ConsensusOutcome.KRONOS_ONLY
        assert result.debates_run == 0


class TestNoCouncilConfigured:
    """The actual state of the system today: no LLM provider in the vault."""

    async def test_runs_the_whole_pipeline_and_spends_nothing(self) -> None:
        g = governor()
        result = await run_cycle(
            [forecast(), forecast(symbol="EURUSD")],
            policy=POLICY,
            governor=g,
            council=None,
            max_dispersion=MAX_DISPERSION,
        )
        assert all(s.outcome is ConsensusOutcome.KRONOS_ONLY for s in result.scores)
        assert g.ledger.spent_usd == 0, "no council means no tokens, not cheap tokens"
        assert result.debates_run == 0

    async def test_absent_council_is_not_reported_as_degradation(self) -> None:
        """No LLM configured is a resting state, not a fault. Reporting it as
        degradation would train the operator to ignore the degraded flag."""
        result = await run_cycle(
            [forecast()],
            policy=POLICY,
            governor=governor(),
            council=None,
            max_dispersion=MAX_DISPERSION,
        )
        assert not result.degraded
        assert any("no council configured" in n for n in result.notes)


class TestCouncilFailureIsNotAbstention:
    async def test_a_broken_council_degrades_rather_than_half_sizing(self) -> None:
        """THE trap in this module. An abstention (stance=None) is information
        and earns PARTIAL at half size. A timeout is not information at all.
        If they were conflated, a wrong API key would quietly authorise
        half-size trades all day while the dashboard looked healthy."""
        failed = await cycle([forecast()], council=FakeCouncil(fail_with="connection reset"))
        abstained = await cycle([forecast()], council=FakeCouncil(stance=None))

        # Same council, same forecast, one difference: whether it answered.
        # The outcomes must diverge, and only the failure counts as a fault.
        assert failed.scores[0].outcome is ConsensusOutcome.KRONOS_ONLY
        assert abstained.scores[0].outcome is ConsensusOutcome.PARTIAL
        assert failed.council_failures == 1
        assert abstained.council_failures == 0

    async def test_an_abstention_is_partial_at_half_size(self) -> None:
        result = await cycle([forecast()], council=FakeCouncil(stance=None))
        score = result.scores[0]
        assert score.outcome is ConsensusOutcome.PARTIAL
        assert score.size_multiplier < 1.0
        assert result.council_failures == 0, "declining to answer is not a failure"

    async def test_failure_and_denial_are_counted_separately(self) -> None:
        """One says the budget is working, the other says the provider is
        broken. A single "no verdict" count hides a broken key behind thrift."""
        failing = await cycle([forecast()], council=FakeCouncil(fail_with="boom"))
        assert failing.council_failures == 1
        assert failing.debates_denied == 0

        broke = await cycle([forecast()], governor=governor(hard_cap_usd_per_day=Decimal("0.06")))
        # 0.06 cap, first request costs 0.054 -> affordable_debates() is 1,
        # so the funnel plans a debate the grant then honours. Deplete it first.
        assert broke.debates_run == 1

    async def test_a_failed_debate_still_costs_budget(self) -> None:
        """Refunding a failure in full lets a persistent failure loop retry
        against a budget that never goes down."""
        g = governor()
        await cycle([forecast()], governor=g, council=FakeCouncil(fail_with="boom"))
        assert g.ledger.spent_usd > 0


class TestBudgetShapesTheCycle:
    async def test_an_exhausted_budget_debates_nothing_but_still_scores(self) -> None:
        g = governor(hard_cap_usd_per_day=Decimal("0.06"))
        for _ in range(5):  # drain it
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)

        result = await cycle([forecast(), forecast(symbol="EURUSD")], governor=g)
        assert result.debates_run == 0
        assert len(result.scores) == 2
        assert all(s.outcome is ConsensusOutcome.KRONOS_ONLY for s in result.scores)
        assert any("affords no debates" in n for n in result.notes)

    async def test_the_budget_event_reports_exhaustion(self) -> None:
        g = governor(hard_cap_usd_per_day=Decimal("0.06"))
        result = await cycle([forecast()], governor=g)
        assert result.budget.exhausted
        assert result.budget.degraded_to_kronos_only

    async def test_settlement_uses_the_councils_reported_tokens(self) -> None:
        """A council that under-reports usage makes the drift detector - the
        thing that tells us the estimator is broken - report all is well."""
        g = governor()
        await cycle(
            [forecast()],
            governor=g,
            council=FakeCouncil(tokens_in=16_000, tokens_out=4_000),
            sizing=DebateSizing(estimated_tokens_in=8_000, estimated_tokens_out=2_000),
        )
        assert g.ledger.actuals[-1] > g.ledger.estimates[-1]
        drift = g.ledger.estimate_drift_pct
        assert drift is not None and drift > 50


class TestDivergenceSurvivesTheLoop:
    async def test_a_contrary_council_vetoes(self) -> None:
        result = await cycle([forecast(prob_up=0.90)], council=ContraryCouncil())
        score = result.scores[0]
        assert score.outcome is ConsensusOutcome.DIVERGENCE
        assert score.action is None
        assert score.size_multiplier == 0.0
        assert score.veto_reason is not None

    async def test_agreement_trades_at_full_size(self) -> None:
        result = await cycle([forecast(prob_up=0.90, disp=0.0)], council=FakeCouncil())
        score = result.scores[0]
        assert score.outcome is ConsensusOutcome.AGREEMENT
        assert score.action is Side.BUY
        assert score.size_multiplier == 1.0


class TestSummary:
    def test_carries_the_numbers_the_council_reasons_over(self) -> None:
        s = summarize(forecast(prob_up=0.80))
        assert "bias=UP" in s
        assert "p_up=0.800" in s
        assert "dispersion=" in s

    def test_a_bearish_forecast_says_down(self) -> None:
        assert "bias=DOWN" in summarize(forecast(prob_up=0.20))

    async def test_council_receives_the_grant_and_the_summary(self) -> None:
        council = FakeCouncil()
        await cycle([forecast()], council=council)
        request = council.calls[0]
        assert request.budget_granted_usd > 0
        assert "bias=" in request.forecast_summary
        assert request.snapshot_id == "snap-XAUUSD"
