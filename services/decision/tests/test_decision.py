"""Governor, ranker and the divergence rule."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from danos_contracts import ConsensusOutcome, Side
from danos_contracts.events import (
    DebateRequest,
    DebateVerdict,
    KronosForecast,
    MarketContext,
    NewsItem,
)
from danos_decision import (
    GrantDecision,
    RankingPolicy,
    TokenGovernor,
    build,
    classify,
    debated,
    kronos_only,
    rank,
)
from decision_builders import CHEAP, FRONTIER, make_governor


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


# See conftest.make_governor: cap >= ceiling >= typical is enforced by the
# constructor, so lowering only the cap would be an incoherent config rather
# than a small budget. Explicit overrides still win, which is what the
# validation tests below rely on.
governor = make_governor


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


class FakeSpendStore:
    """Records what was persisted, and can be preloaded with a prior day."""

    def __init__(self, spent: Decimal = Decimal(0), debates: int = 0) -> None:
        self.spent = spent
        self.debates = debates
        self.recorded: list[dict[str, object]] = []
        self.fail_record = False

    async def today_total(self, day: date) -> tuple[Decimal, int]:
        return self.spent, self.debates

    async def record(self, **kw: object) -> None:
        if self.fail_record:
            msg = "database is down"
            raise RuntimeError(msg)
        self.recorded.append(kw)


class TestTheCapSurvivesARestart:
    """The ledger is in memory and the runner builds a fresh governor on every
    start. Without restoring, a crash-looping process got a FULL DAILY BUDGET
    on each attempt - the financial circuit breaker defeated by a restart loop.

    This is not hypothetical: the runner crash-looped twice in one afternoon,
    on a missing mandate and on a read-only vault mount.
    """

    async def test_a_restored_governor_knows_what_was_already_spent(self) -> None:
        gov = make_governor(hard_cap_usd_per_day=Decimal("1.00"))
        await gov.load(FakeSpendStore(spent=Decimal("0.80"), debates=16))

        assert gov.ledger.spent_usd == Decimal("0.80")
        assert gov.ledger.debates == 16
        assert gov.remaining_usd == Decimal("0.20")

    async def test_a_budget_already_spent_denies_immediately(self) -> None:
        """The point of the whole exercise: a restart must not hand back a
        budget that today has already used."""
        gov = make_governor(hard_cap_usd_per_day=Decimal("1.00"))
        await gov.load(FakeSpendStore(spent=Decimal("1.00"), debates=20))

        grant = gov.request(estimated_tokens_in=8000, estimated_tokens_out=2000)
        assert grant.decision is not GrantDecision.GRANTED

    async def test_loading_does_not_reset_anything(self) -> None:
        """A load that cleared the ledger would present as a fresh budget -
        which is the bug, arrived at from the other direction."""
        gov = make_governor(hard_cap_usd_per_day=Decimal("1.00"))
        await gov.load(FakeSpendStore(spent=Decimal("0.50"), debates=10))
        assert gov.ledger.spent_usd == Decimal("0.50")

    async def test_an_unloaded_governor_still_works(self) -> None:
        """A test, a backtest or the replay harness has no store. It must not
        be required - only the runner's startup path loads one."""
        gov = make_governor()
        assert gov.request(estimated_tokens_in=100, estimated_tokens_out=50)


class TestSpendIsPersisted:
    async def test_a_settled_debate_is_recorded(self) -> None:
        store = FakeSpendStore()
        gov = make_governor()
        await gov.load(store)
        gov.request(estimated_tokens_in=8000, estimated_tokens_out=2000)

        await gov.settle_and_record(
            trace_id="t-1", model="qwen2.5:3b",
            actual_tokens_in=7000, actual_tokens_out=1800,
        )
        assert len(store.recorded) == 1
        assert store.recorded[0]["trace_id"] == "t-1"

    async def test_both_the_estimate_and_the_actual_are_kept(self) -> None:
        """Drift is the difference between them. Storing only the actual makes
        a broken estimator invisible after a restart."""
        store = FakeSpendStore()
        gov = make_governor()
        await gov.load(store)
        gov.request(estimated_tokens_in=8000, estimated_tokens_out=2000)
        await gov.settle_and_record(
            trace_id="t-1", model="m", actual_tokens_in=100, actual_tokens_out=50
        )

        row = store.recorded[0]
        est, actual = row["usd_est"], row["usd_actual"]
        assert isinstance(est, Decimal)
        assert isinstance(actual, Decimal)
        assert est > actual

    async def test_a_recording_failure_does_not_break_the_tick(self) -> None:
        """Bookkeeping must never turn a completed debate into an exception on
        the trading path - but it is logged loudly, because unrecorded spend is
        spend the cap will not see after a restart."""
        store = FakeSpendStore()
        store.fail_record = True
        gov = make_governor()
        await gov.load(store)
        gov.request(estimated_tokens_in=8000, estimated_tokens_out=2000)

        correction = await gov.settle_and_record(
            trace_id="t-1", model="m", actual_tokens_in=100, actual_tokens_out=50
        )
        assert isinstance(correction, Decimal)

    async def test_settle_without_a_store_is_still_settled(self) -> None:
        gov = make_governor()
        gov.request(estimated_tokens_in=8000, estimated_tokens_out=2000)
        before = gov.ledger.spent_usd
        await gov.settle_and_record(
            trace_id="t", model="m", actual_tokens_in=10, actual_tokens_out=5
        )
        assert gov.ledger.spent_usd < before


def context(symbol: str = "XAUUSD", *, empty: bool = False) -> MarketContext:
    if empty:
        return MarketContext(symbol=symbol, fetched_at=datetime.now(UTC), source="test")
    return MarketContext(
        symbol=symbol,
        fetched_at=datetime.now(UTC),
        headlines=[
            NewsItem(
                published_at=datetime.now(UTC),
                title="Gold slides as the dollar firms on hawkish minutes",
                source="test-wire",
            )
        ],
        macro={"dxy": "104.2"},
        source="test",
    )


class TestADivergenceNeedsTwoEpistemologies:
    """The divergence rule is the most valuable line in the system, and it was
    unable to do its job for the whole of M3.

    DebateRequest carried exactly one piece of context - `forecast_summary`,
    Kronos's own numbers restated. So the "narrative half" was a language model
    paraphrasing the quantitative half. A contrary stance from it meant the
    model disagreed with arithmetic it had been shown, not that two views of
    the world disagreed - and the desk vetoed on it.
    """

    def test_a_contrary_stance_WITHOUT_context_is_not_a_divergence(self) -> None:
        """It degrades to PARTIAL: the desk sizes down because the halves did
        not line up, and does not claim a veto it cannot justify."""
        fc = forecast(prob_up=0.85)
        v = DebateVerdict(
            symbol="XAUUSD", stance=Side.SELL, confidence=0.8,
            agent_votes={}, transcript_ref="", tokens_in=1, tokens_out=1,
            cost_usd_actual=Decimal(0), model="m",
            had_independent_basis=False,
        )
        outcome, veto = classify(fc, v)
        assert outcome is ConsensusOutcome.PARTIAL
        assert veto is None

    def test_the_SAME_stance_WITH_context_is_a_divergence(self) -> None:
        """The identical disagreement, from a council that actually saw news,
        is the veto the rule exists for."""
        fc = forecast(prob_up=0.85)
        v = DebateVerdict(
            symbol="XAUUSD", stance=Side.SELL, confidence=0.8,
            agent_votes={}, transcript_ref="", tokens_in=1, tokens_out=1,
            cost_usd_actual=Decimal(0), model="m",
            had_independent_basis=True,
        )
        outcome, veto = classify(fc, v)
        assert outcome is ConsensusOutcome.DIVERGENCE
        assert veto and "epistemologies" in veto

    def test_agreement_is_unaffected_by_the_lack_of_context(self) -> None:
        """Only the VETO needs an independent basis. A council that agrees adds
        no claim the quantitative half did not already make."""
        fc = forecast(prob_up=0.85)
        v = DebateVerdict(
            symbol="XAUUSD", stance=Side.BUY, confidence=0.9,
            agent_votes={}, transcript_ref="", tokens_in=1, tokens_out=1,
            cost_usd_actual=Decimal(0), model="m",
            had_independent_basis=False,
        )
        assert classify(fc, v)[0] is ConsensusOutcome.AGREEMENT


class TestWhatCountsAsAnIndependentBasis:
    def test_no_context_at_all(self) -> None:
        req = debate_request(ctx=None)
        assert req.has_independent_basis is False

    def test_an_EMPTY_context_object_is_still_nothing(self) -> None:
        """A news outage returns a MarketContext with no headlines rather than
        raising, so the desk keeps trading on bars. The object existing must
        not be mistaken for the council having information."""
        req = debate_request(ctx=context(empty=True))
        assert req.has_independent_basis is False

    def test_headlines_are_an_independent_basis(self) -> None:
        assert debate_request(ctx=context()).has_independent_basis is True

    def test_macro_alone_is_enough(self) -> None:
        only_macro = MarketContext(
            symbol="XAUUSD", fetched_at=datetime.now(UTC),
            macro={"dxy": "104.2"}, source="test",
        )
        assert debate_request(ctx=only_macro).has_independent_basis is True


class TestThePromptSaysWhenItKnowsNothing:
    def test_the_absent_case_is_spelled_out(self) -> None:
        """The prompt used to ask "does the current market context corroborate
        this?" while supplying none, so the model answered from its priors and
        returned a confident stance. Saying so makes abstention the obvious
        answer instead of invention."""
        from danos_decision.llm import _user_prompt

        text = _user_prompt(debate_request(ctx=None))
        assert "NONE AVAILABLE" in text
        assert "Abstain" in text

    def test_the_headlines_reach_the_prompt(self) -> None:
        from danos_decision.llm import _user_prompt

        text = _user_prompt(debate_request(ctx=context()))
        assert "dollar firms" in text
        assert "dxy" in text

    def test_the_fetch_time_reaches_the_prompt(self) -> None:
        """Stale news is worse than none: a council reasoning from yesterday's
        headlines about today's move is confidently wrong in a way that reads
        as insight."""
        from danos_decision.llm import _user_prompt

        ctx = context()
        assert ctx.fetched_at.isoformat() in _user_prompt(debate_request(ctx=ctx))


def debate_request(*, ctx: MarketContext | None) -> DebateRequest:
    return DebateRequest(
        symbol="XAUUSD",
        edge_score=0.9,
        budget_granted_usd=Decimal("0.05"),
        estimated_tokens=10_000,
        snapshot_id="snap-1",
        forecast_summary="p50 3355, up 85%",
        context=ctx,
    )
