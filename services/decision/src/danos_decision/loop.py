"""One decision cycle: forecasts in, consensus out.

    forecasts (ALL symbols, cheap, no tokens)
        │
        ├─► rank            order by edge, cut to what the budget affords
        │
        ├─► governor.request   per candidate, BEFORE any call is made
        │       │
        │       ├─ denied ──────────────► no verdict  ─┐
        │       └─ granted ─► council ─► verdict ──────┤
        │                        │                     │
        │                        └─ CouncilError ─► no verdict
        │                                              │
        └─► consensus.build(forecast, verdict) ◄───────┘
                    │
                    └─► ConsensusScore for EVERY forecast, always

EVERY FORECAST PRODUCES A CONSENSUS. Candidates that lost the budget race, that
scored below the edge floor, or whose debate failed are not dropped - they reach
the desk as kronos_only and the mandate decides whether one epistemology is
enough. Dropping them would make a degraded system look like an idle one, and
"nothing to trade" and "I stopped being able to think" must never render the
same on a dashboard.

The governor is asked twice on purpose. `affordable_debates()` sets the funnel
width for the cycle; `request()` is the actual authority, and it can still deny
an individual candidate whose prompt came out oversized. Width is a plan, the
grant is a decision.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from danos_contracts.events import (
    ConsensusScore,
    DebateRequest,
    DebateVerdict,
    GovernorBudget,
    KronosForecast,
    MarketContext,
)

from danos_decision import consensus
from danos_decision.council import Council, CouncilError
from danos_decision.governor import GrantDecision, TokenGovernor
from danos_decision.ranker import RankingPolicy, rank

log = logging.getLogger("danos.decision.loop")


class DebateOutcome(StrEnum):
    """Why a planned debate did or did not yield a verdict.

    DENIED and FAILED both produce kronos_only consensus but mean opposite
    things operationally: one says the budget is working, the other says the
    provider is broken. Reporting them as a single "no verdict" count hides a
    broken API key behind normal-looking thrift.
    """

    COMPLETED = "completed"
    DENIED = "denied"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DebateSizing:
    """What we expect one debate to cost in tokens.

    An estimate, not a measurement - which is exactly why the governor settles
    against actuals afterwards and reports the drift.
    """

    estimated_tokens_in: int = 8_000
    estimated_tokens_out: int = 2_000

    def __post_init__(self) -> None:
        if self.estimated_tokens_in <= 0 or self.estimated_tokens_out <= 0:
            msg = "token estimates must be positive"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class CycleResult:
    scores: list[ConsensusScore]
    budget: GovernorBudget
    debates_run: int
    debates_denied: int
    council_failures: int
    notes: list[str] = field(default_factory=list)

    # symbol -> the verdict that produced its score, when one did.
    #
    # CARRIED OUT, not just counted. The verdict holds the per-agent votes and
    # the council's reasoning, and it was being built on every debate and
    # dropped one line later - consensus.build() consumed it and nothing else
    # ever saw it. `debates` had readers and no writer for the same reason.
    #
    # Absent for a candidate means no debate produced a verdict: kronos-only,
    # the governor denied it, or the council failed. Those are three different
    # things and `debates_denied` / `council_failures` keep them apart.
    verdicts: dict[str, DebateVerdict] = field(default_factory=dict)

    @property
    def degraded(self) -> bool:
        """True when at least one candidate reached the desk without a narrative
        check it was supposed to get."""
        return self.debates_denied > 0 or self.council_failures > 0


def summarize(f: KronosForecast) -> str:
    """The pre-computed numeric context injected into the prompt.

    The council reasons about THESE NUMBERS rather than raw OHLCV arrays. That
    is a cost decision as much as a quality one: a few hundred tokens of
    distilled statistics instead of a few thousand of candles, and the model
    stops re-deriving arithmetic it is bad at anyway.

    `bias=UP|DOWN` is a stable marker; test councils key off it.
    """
    bias = "UP" if f.direction_prob_up > 0.5 else "DOWN"
    return (
        f"{f.symbol} bias={bias} p_up={f.direction_prob_up:.3f} "
        f"horizon={f.horizon_bars} bars samples={f.sample_count} "
        f"expected_move={f.expected_move_pct:+.2f}% dispersion={f.dispersion:.4f} "
        f"p10={f.p10} p50={f.p50} p90={f.p90} "
        f"sampled_low_p05={f.low_p05} sampled_high_p95={f.high_p95} "
        f"model={f.model}"
    )


async def run_cycle(
    forecasts: list[KronosForecast],
    *,
    policy: RankingPolicy,
    governor: TokenGovernor,
    council: Council | None,
    max_dispersion: float,
    sizing: DebateSizing | None = None,
    contexts: dict[str, MarketContext] | None = None,
) -> CycleResult:
    """Run one full decision cycle. Pure with respect to I/O except the council.

    `contexts` is the council's SECOND epistemology - news and macro per
    symbol. Absent, the council sees only Kronos's own summary, and a contrary
    stance from it is a model arguing with arithmetic rather than a second view
    of the world. `consensus.classify` refuses to call that a divergence.
    """
    sizing = sizing or DebateSizing()
    contexts = contexts or {}
    notes: list[str] = []

    # No council configured is not an error and not a degradation: it is the
    # system's actual resting state before an LLM provider is in the vault.
    # Asking for zero debates keeps the ranker honest about why nothing runs.
    if council is None:
        affordable = 0
        notes.append("no council configured; every candidate is kronos_only")
    else:
        affordable = governor.affordable_debates()
        if affordable == 0:
            notes.append("budget affords no debates this cycle")

    candidates = rank(forecasts, policy, affordable_debates=affordable)

    scores: list[ConsensusScore] = []
    verdicts: dict[str, DebateVerdict] = {}
    debates_run = 0
    debates_denied = 0
    council_failures = 0

    for candidate in candidates:
        verdict: DebateVerdict | None = None

        if candidate.will_debate and council is not None:
            outcome, verdict = await _debate(
                candidate.forecast,
                council=council,
                governor=governor,
                sizing=sizing,
                notes=notes,
                context=contexts.get(candidate.forecast.symbol),
            )
            match outcome:
                case DebateOutcome.COMPLETED:
                    debates_run += 1
                case DebateOutcome.DENIED:
                    debates_denied += 1
                case DebateOutcome.FAILED:
                    council_failures += 1

        if verdict is not None:
            verdicts[candidate.forecast.symbol] = verdict
        scores.append(consensus.build(candidate.forecast, verdict, max_dispersion=max_dispersion))

    return CycleResult(
        scores=scores,
        verdicts=verdicts,
        budget=_budget_event(governor),
        debates_run=debates_run,
        debates_denied=debates_denied,
        council_failures=council_failures,
        notes=notes,
    )


async def _debate(
    forecast: KronosForecast,
    *,
    council: Council,
    governor: TokenGovernor,
    sizing: DebateSizing,
    notes: list[str],
    context: MarketContext | None,
) -> tuple[DebateOutcome, DebateVerdict | None]:
    """Grant, then deliberate.

    Reports WHY there is no verdict rather than only that there isn't one:
    "we could not afford to ask" and "we asked and it broke" need different
    responses from an operator, and both are invisible if the caller only sees
    a None.
    """
    grant = governor.request(
        estimated_tokens_in=sizing.estimated_tokens_in,
        estimated_tokens_out=sizing.estimated_tokens_out,
    )
    if not grant.approved:
        notes.append(f"{forecast.symbol}: {grant.decision.value} - {grant.detail}")
        if grant.decision is GrantDecision.DENIED_PER_DEBATE_CEILING:
            log.warning("%s: prompt sizing looks wrong - %s", forecast.symbol, grant.detail)
        return DebateOutcome.DENIED, None

    request = DebateRequest(
        symbol=forecast.symbol,
        edge_score=forecast.edge_score,
        budget_granted_usd=grant.estimated_usd,
        estimated_tokens=grant.estimated_tokens,
        snapshot_id=forecast.snapshot_id,
        forecast_summary=summarize(forecast),
        context=context,
    )

    try:
        verdict = await council.deliberate(request)
    except CouncilError as exc:
        # NOT an abstention. We learned nothing, so there is no narrative view
        # to weigh - the candidate degrades to kronos_only rather than trading
        # at the half size an abstention would earn.
        notes.append(f"council failed for {forecast.symbol}: {exc}")
        log.warning("council failed for %s: %s", forecast.symbol, exc)
        _settle_unused(governor, sizing)
        return DebateOutcome.FAILED, None

    governor.settle(
        actual_tokens_in=verdict.tokens_in,
        actual_tokens_out=verdict.tokens_out,
    )
    return DebateOutcome.COMPLETED, verdict


def _settle_unused(governor: TokenGovernor, sizing: DebateSizing) -> None:
    """Release the reservation for a debate that never produced a verdict.

    A failed call still consumed SOME tokens upstream in most cases, but we
    cannot know how many, so we settle at the estimate rather than refunding to
    zero. Refunding in full would let a persistent failure loop retry against a
    budget that never goes down.
    """
    governor.settle(
        actual_tokens_in=sizing.estimated_tokens_in,
        actual_tokens_out=sizing.estimated_tokens_out,
    )


def _budget_event(governor: TokenGovernor) -> GovernorBudget:
    return GovernorBudget(
        spent_today_usd=max(Decimal(0), governor.ledger.spent_usd),
        hard_cap_usd=governor.hard_cap,
        soft_cap_pct=governor.soft_cap_pct,
        debates_today=governor.ledger.debates,
        debates_denied_today=governor.ledger.denials,
        exhausted=governor.exhausted,
        degraded_to_kronos_only=governor.exhausted,
        estimate_vs_actual_drift_pct=governor.ledger.estimate_drift_pct,
    )
