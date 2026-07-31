"""Governor, ranker and the divergence rule."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_contracts import ConsensusOutcome, Side
from danos_contracts.events import DebateVerdict, KronosForecast
from danos_decision import (
    GrantDecision,
    ModelPricing,
    RankingPolicy,
    TokenGovernor,
    build,
    classify,
    debated,
    kronos_only,
    rank,
)

# Roughly frontier-tier pricing. Supplied per test, never a module default -
# vendors differ by an order of magnitude.
FRONTIER = ModelPricing(input_per_mtok=Decimal(3), output_per_mtok=Decimal(15))
CHEAP = ModelPricing(input_per_mtok=Decimal("0.27"), output_per_mtok=Decimal("1.10"))

# The yardstick the governor measures affordability against. One 8k-in/2k-out
# debate at FRONTIER costs 0.054, so "typical" sits just under a real debate.
TYPICAL = Decimal("0.05")


def forecast(
    *, symbol: str = "XAUUSD", prob_up: float = 0.80, move: float = 1.0, disp: float = 0.02
) -> KronosForecast:
    return KronosForecast(
        snapshot_id="snap-1",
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
        expected_move_pct=move,
        dispersion=disp,
        edge_score=abs(move) * (abs(prob_up - 0.5) * 2) / (1 + disp),
        latency_ms=300,
    )


def verdict(*, stance: Side | None = Side.BUY, confidence: float = 0.80) -> DebateVerdict:
    return DebateVerdict(
        symbol="XAUUSD",
        stance=stance,
        confidence=confidence,
        agent_votes={"macro": "bull", "technical": "bull"},
        transcript_ref="trace-1",
        tokens_in=8000,
        tokens_out=2000,
        cost_usd_actual=Decimal("0.054"),
        model="test",
    )


def governor(**over: object) -> TokenGovernor:
    base: dict[str, object] = {
        "pricing": FRONTIER,
        "hard_cap_usd_per_day": Decimal("1.00"),
    }
    base.update(over)
    # cap >= ceiling >= typical, so a test that lowers the cap gets a coherent
    # config rather than a constructor error. Explicit overrides still win,
    # which is what the validation tests rely on.
    if "per_debate_ceiling_usd" not in base:
        cap = base["hard_cap_usd_per_day"]
        assert isinstance(cap, Decimal)
        base["per_debate_ceiling_usd"] = min(Decimal("0.30"), cap)
    if "typical_debate_cost_usd" not in base:
        ceiling = base["per_debate_ceiling_usd"]
        assert isinstance(ceiling, Decimal)
        base["typical_debate_cost_usd"] = min(TYPICAL, ceiling)
    return TokenGovernor(**base)  # type: ignore[arg-type]


class TestGovernorGrantsBeforeSpending:
    def test_a_normal_request_is_granted_and_reserved(self) -> None:
        g = governor()
        grant = g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert grant.approved
        assert g.ledger.spent_usd > 0, "the reservation moves the ledger IMMEDIATELY"

    def test_reservation_happens_at_grant_not_at_completion(self) -> None:
        """Reserving on completion lets concurrent requests each see the full
        remaining budget and collectively blow through it."""
        g = governor()
        before = g.remaining_usd
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert g.remaining_usd < before

    def test_daily_cap_denies_and_says_so(self) -> None:
        # Room for exactly one debate. The second must be refused by the CAP,
        # not by the per-debate ceiling - the two denials mean different things
        # and prescribe different fixes.
        g = governor(hard_cap_usd_per_day=Decimal("0.10"))
        assert g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000).approved

        grant = g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert grant.decision is GrantDecision.DENIED_DAILY_CAP
        assert "Kronos-only" in grant.detail

    def test_an_oversized_estimate_is_treated_as_a_BUG_not_a_complex_setup(self) -> None:
        """A 500k-token prompt is a context-assembly bug. Denying it surfaces
        the bug instead of quietly paying for it."""
        g = governor()
        grant = g.request(estimated_tokens_in=500_000, estimated_tokens_out=50_000)
        assert grant.decision is GrantDecision.DENIED_PER_DEBATE_CEILING
        assert "oversized prompt" in grant.detail

    def test_denials_do_not_spend(self) -> None:
        g = governor(hard_cap_usd_per_day=Decimal("0.10"))
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        before = g.ledger.spent_usd

        assert not g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000).approved
        assert g.ledger.spent_usd == before

    def test_exhaustion_is_reachable_and_reported(self) -> None:
        """Exhaustion must be a state the system can actually ENTER.

        Defined as `remaining <= 0` it never is: the gate denies a request
        before spending it, so the balance parks a few cents short and stays
        there forever while every debate is quietly refused. The flag that
        drives kronos-only degradation has to mean "cannot afford the next
        one".
        """
        g = governor()
        for _ in range(50):
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)

        assert g.exhausted
        assert g.affordable_debates() == 0
        assert not g.fully_spent, "the literal zero is the state we do NOT reach"
        assert g.remaining_usd > 0

    def test_soft_cap_trips_before_the_hard_cap(self) -> None:
        g = governor()
        assert g.ledger.spent_usd == 0

        # Bounded rather than `while`: if the caps ever stop tripping, this
        # should fail the suite, not hang it.
        for _ in range(100):
            if g.past_soft_cap or g.exhausted:
                break
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)

        assert g.past_soft_cap
        assert not g.exhausted, "the soft cap must warn while budget remains"

    def test_incoherent_configuration_is_refused(self) -> None:
        with pytest.raises(ValueError, match="hard_cap"):
            governor(hard_cap_usd_per_day=Decimal(0))
        with pytest.raises(ValueError, match="per_debate_ceiling"):
            governor(per_debate_ceiling_usd=Decimal(99))
        with pytest.raises(ValueError, match="typical_debate_cost_usd"):
            governor(typical_debate_cost_usd=Decimal(99))
        with pytest.raises(ValueError, match="soft_cap_pct"):
            governor(soft_cap_pct=1.5)


class TestSettlementAndDrift:
    def test_settling_corrects_the_reservation(self) -> None:
        g = governor()
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        reserved = g.ledger.spent_usd
        correction = g.settle(actual_tokens_in=9_000, actual_tokens_out=2_500)
        assert correction > 0, "the debate cost more than estimated"
        assert g.ledger.spent_usd == reserved + correction

    def test_a_cheaper_debate_refunds(self) -> None:
        g = governor()
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        reserved = g.ledger.spent_usd
        g.settle(actual_tokens_in=4_000, actual_tokens_out=1_000)
        assert g.ledger.spent_usd < reserved

    def test_drift_is_measurable(self) -> None:
        """Persistent drift means the ESTIMATOR is broken, not that setups got
        complex. Measurable, so it can be noticed rather than absorbed."""
        g = governor()
        for _ in range(5):
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
            g.settle(actual_tokens_in=16_000, actual_tokens_out=4_000)
        drift = g.ledger.estimate_drift_pct
        assert drift is not None
        assert drift > 50, "consistently doubling actuals should show as large drift"

    def test_no_drift_before_any_settlement(self) -> None:
        g = governor()
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert g.ledger.estimate_drift_pct is None


class TestBudgetRollover:
    def test_a_new_day_resets_the_ledger(self) -> None:
        g = governor()
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert g.ledger.spent_usd > 0

        tomorrow = datetime.now(UTC) + timedelta(days=1)
        g.request(estimated_tokens_in=1, estimated_tokens_out=1, now=tomorrow)
        assert g.ledger.debates == 1, "yesterday's debates do not carry over"


class TestCheaperModelsBuyMoreThinking:
    def test_pricing_changes_how_many_debates_a_cap_affords(self) -> None:
        """The concrete reason provider choice is a config value: the same $1/day
        buys an order of magnitude more thinking on a cheap model."""
        frontier = governor(pricing=FRONTIER)
        cheap = governor(pricing=CHEAP)

        def burn(g: TokenGovernor) -> int:
            n = 0
            while g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000).approved:
                n += 1
            return n

        assert burn(cheap) > burn(frontier) * 5


class TestFunnelTapers:
    def test_affordable_debates_falls_as_budget_depletes(self) -> None:
        g = governor()
        start = g.affordable_debates()

        for _ in range(5):
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert g.affordable_debates() < start

    def test_exhausted_budget_affords_nothing(self) -> None:
        g = governor(hard_cap_usd_per_day=Decimal("0.06"))
        g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
        assert g.affordable_debates() == 0

    def test_affordability_and_exhaustion_cannot_disagree(self) -> None:
        """One yardstick, one owner. Two copies of the typical cost would let
        the funnel claim a debate is affordable while the degradation flag says
        the budget is spent."""
        g = governor()
        for _ in range(50):
            g.request(estimated_tokens_in=8_000, estimated_tokens_out=2_000)
            assert g.exhausted is (g.affordable_debates() == 0)


class TestRanker:
    POLICY = RankingPolicy(min_edge_score=0.10, max_debates_per_cycle=5)

    def _universe(self) -> list[KronosForecast]:
        return [
            forecast(symbol="XAUUSD", prob_up=0.95, move=2.0),
            forecast(symbol="EURUSD", prob_up=0.85, move=1.2),
            forecast(symbol="GBPUSD", prob_up=0.70, move=0.8),
            forecast(symbol="USDJPY", prob_up=0.52, move=0.1),  # near coin flip
            forecast(symbol="AUDUSD", prob_up=0.50, move=5.0),  # exact coin flip
        ]

    def test_orders_by_edge_descending(self) -> None:
        out = rank(self._universe(), self.POLICY, affordable_debates=10)
        scores = [c.edge_score for c in out]
        assert scores == sorted(scores, reverse=True)
        assert out[0].symbol == "XAUUSD"

    def test_a_coin_flip_is_never_debated_however_big_the_move(self) -> None:
        """Spending tokens on a coin flip because budget remains is not thrift,
        it is noise with a receipt."""
        out = rank(self._universe(), self.POLICY, affordable_debates=99)
        flip = next(c for c in out if c.symbol == "AUDUSD")
        assert not flip.will_debate
        assert "below the" in flip.reason

    def test_budget_narrows_the_funnel(self) -> None:
        wide = debated(rank(self._universe(), self.POLICY, affordable_debates=10))
        narrow = debated(rank(self._universe(), self.POLICY, affordable_debates=1))
        assert len(narrow) == 1
        assert len(wide) > len(narrow)
        assert narrow[0].symbol == "XAUUSD", "the last affordable debate goes to the best edge"

    def test_zero_budget_debates_nothing_but_drops_nothing(self) -> None:
        out = rank(self._universe(), self.POLICY, affordable_debates=0)
        assert debated(out) == []
        assert len(kronos_only(out)) == 5, "degraded candidates still reach the desk"

    def test_policy_cap_binds_when_it_is_tighter_than_budget(self) -> None:
        tight = RankingPolicy(min_edge_score=0.0, max_debates_per_cycle=2)
        out = debated(rank(self._universe(), tight, affordable_debates=99))
        assert len(out) == 2
        assert (
            "policy caps"
            in next(
                c for c in rank(self._universe(), tight, affordable_debates=99) if not c.will_debate
            ).reason
        )

    def test_negative_budget_is_refused(self) -> None:
        with pytest.raises(ValueError, match="affordable_debates"):
            rank([], self.POLICY, affordable_debates=-1)

    def test_incoherent_policy_is_refused(self) -> None:
        with pytest.raises(ValueError, match="min_edge_score"):
            RankingPolicy(min_edge_score=-0.1, max_debates_per_cycle=5)
        with pytest.raises(ValueError, match="max_debates_per_cycle"):
            RankingPolicy(min_edge_score=0.1, max_debates_per_cycle=-1)


class TestDivergenceRule:
    """The most valuable line in the system."""

    def test_same_direction_and_both_confident_is_agreement(self) -> None:
        outcome, veto = classify(forecast(prob_up=0.90), verdict(stance=Side.BUY, confidence=0.85))
        assert outcome is ConsensusOutcome.AGREEMENT
        assert veto is None

    def test_OPPOSITE_directions_is_a_VETO(self) -> None:
        outcome, veto = classify(forecast(prob_up=0.90), verdict(stance=Side.SELL))
        assert outcome is ConsensusOutcome.DIVERGENCE
        assert veto is not None
        assert "information, not noise" in veto

    def test_one_weak_view_is_partial_not_agreement(self) -> None:
        outcome, _ = classify(forecast(prob_up=0.90), verdict(confidence=0.40))
        assert outcome is ConsensusOutcome.PARTIAL

    def test_weak_quant_is_also_partial(self) -> None:
        outcome, _ = classify(forecast(prob_up=0.56), verdict(confidence=0.90))
        assert outcome is ConsensusOutcome.PARTIAL

    def test_no_verdict_is_kronos_only_not_agreement(self) -> None:
        outcome, veto = classify(forecast(), None)
        assert outcome is ConsensusOutcome.KRONOS_ONLY
        assert veto is None

    def test_an_exact_coin_flip_cannot_be_corroborated(self) -> None:
        outcome, veto = classify(forecast(prob_up=0.5), verdict())
        assert outcome is ConsensusOutcome.DIVERGENCE
        assert veto is not None
        assert "coin flip" in veto

    def test_a_council_declining_to_take_a_side_is_partial(self) -> None:
        outcome, _ = classify(forecast(prob_up=0.90), verdict(stance=None))
        assert outcome is ConsensusOutcome.PARTIAL


class TestConsensusBuild:
    def test_divergence_produces_no_action_and_zero_size(self) -> None:
        c = build(forecast(prob_up=0.90), verdict(stance=Side.SELL), max_dispersion=0.10)
        assert c.outcome is ConsensusOutcome.DIVERGENCE
        assert c.action is None
        assert c.size_multiplier == 0.0
        assert c.suggested_stop is None
        assert c.veto_reason

    def test_agreement_carries_a_side_and_a_stop(self) -> None:
        c = build(forecast(prob_up=0.90), verdict(stance=Side.BUY), max_dispersion=0.10)
        assert c.action is Side.BUY
        assert c.size_multiplier > 0
        assert c.suggested_stop == Decimal(3335)
        assert c.suggested_target == Decimal(3375)

    def test_a_short_flips_stop_and_target(self) -> None:
        c = build(forecast(prob_up=0.10), verdict(stance=Side.SELL), max_dispersion=0.10)
        assert c.action is Side.SELL
        assert c.suggested_stop == Decimal(3375)
        assert c.suggested_target == Decimal(3335)

    def test_partial_sizes_smaller_than_agreement(self) -> None:
        full = build(forecast(prob_up=0.90), verdict(confidence=0.85), max_dispersion=0.10)
        part = build(forecast(prob_up=0.90), verdict(confidence=0.40), max_dispersion=0.10)
        assert part.size_multiplier < full.size_multiplier

    def test_dispersion_narrows_size_on_top_of_the_outcome(self) -> None:
        tight = build(forecast(disp=0.01), verdict(), max_dispersion=0.10)
        wide = build(forecast(disp=0.08), verdict(), max_dispersion=0.10)
        assert wide.size_multiplier < tight.size_multiplier

    def test_size_never_exceeds_one(self) -> None:
        c = build(forecast(prob_up=1.0, disp=0.0), verdict(confidence=1.0), max_dispersion=0.10)
        assert c.size_multiplier <= 1.0

    def test_kronos_only_keeps_its_size_and_flags_the_outcome(self) -> None:
        """Whether it TRADES is the mandate's call, not a sizing decision
        smuggled in here."""
        c = build(forecast(prob_up=0.90), None, max_dispersion=0.10)
        assert c.outcome is ConsensusOutcome.KRONOS_ONLY
        assert c.size_multiplier > 0
        assert c.narrative_confidence is None
