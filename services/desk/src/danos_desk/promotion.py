"""Promotion gates. The asymmetry with demotion is the whole design.

    DEMOTION   automatic, instant, local, no human. Survives brain loss.
    PROMOTION  statistical AND human-confirmed. Never automatic. Never here.

`ExecutionMode` has `.demote()` and deliberately no `.promote()`. This module
does not add one. It produces an ASSESSMENT - a recommendation with every
criterion named - and `confirm_promotion()` is the only way a mode goes up,
requiring a human identity that is written to the audit log beside it. The
database enforces the same rule independently:

    CHECK (NOT promoted OR human_confirmed_by IS NOT NULL)

Two locks, because this is the constraint standing between the machine and
real money, and code that can be edited is not the same as a schema that
refuses the row.

WHAT COUNTS AS A CLEAN DAY. A day containing a demotion, a kill switch, or a
staleness event is NOT clean, and it does not count toward the required run.
Counting calendar days instead would let a desk that demoted on day 3 and
recovered still claim ten days of evidence - which is precisely the run you
would want to look at twice.

The gate REFUSES rather than approves by default. Every unmet criterion is
named, because "not ready" without a reason is a number someone argues with,
and a named list is one they act on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from danos_contracts import ExecutionMode

# The PRD's proving clock. Ten CLEAN trading days, not ten calendar days.
DEFAULT_REQUIRED_CLEAN_DAYS = 10

# Below this, a win rate cannot distinguish an edge from a coin flip, and
# promotion on it would be promotion on noise.
DEFAULT_MIN_TRADES = 30


@dataclass(frozen=True, slots=True)
class PromotionCriteria:
    """What a mode must show before a human is even asked.

    Deliberately conservative, and deliberately explicit: a criteria object
    that can be constructed from environment variables would let a typo widen
    the gate between demo and real money.
    """

    required_clean_days: int = DEFAULT_REQUIRED_CLEAN_DAYS
    min_trades: int = DEFAULT_MIN_TRADES
    max_demotions: int = 0
    max_drawdown_pct: float = 10.0
    require_positive_expectancy: bool = True

    def __post_init__(self) -> None:
        if self.required_clean_days < 1:
            msg = "required_clean_days must be at least 1"
            raise ValueError(msg)
        if self.min_trades < 1:
            msg = "min_trades must be at least 1"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PromotionEvidence:
    """What actually happened at the current mode.

    `clean_days` is supplied rather than derived from `days_observed` minus
    incidents, because the caller knows which days had incidents and this
    module should not guess.
    """

    mode: ExecutionMode
    days_observed: int
    clean_days: int
    trades: int
    demotions: int
    kill_switches: int
    staleness_events: int
    net_pnl: Decimal
    max_drawdown_pct: float

    def __post_init__(self) -> None:
        if self.clean_days > self.days_observed:
            msg = "clean_days cannot exceed days_observed"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PromotionAssessment:
    from_mode: ExecutionMode
    to_mode: ExecutionMode | None
    unmet: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """Ready for a HUMAN to consider. Never ready to act on its own."""
        return self.to_mode is not None and not self.unmet

    def summary(self) -> str:
        if self.to_mode is None:
            return f"{self.from_mode.value} is the ceiling; there is nothing above it"
        if self.unmet:
            return (
                f"NOT READY to promote {self.from_mode.value} -> {self.to_mode.value}. "
                f"Unmet: {'; '.join(self.unmet)}"
            )
        return (
            f"Ready for REVIEW: {self.from_mode.value} -> {self.to_mode.value}. "
            f"A human must confirm; this is a recommendation, not a decision."
        )


def next_mode(mode: ExecutionMode) -> ExecutionMode | None:
    """One level up, or None at the ceiling.

    Not a method on ExecutionMode on purpose. `.demote()` lives there because
    demotion is something the enum does to itself automatically; promotion is
    something a person does, and putting `.promote()` beside `.demote()` would
    make the two look like peers.
    """
    order = [
        ExecutionMode.SHADOW,
        ExecutionMode.PAPER,
        ExecutionMode.DEMO,
        ExecutionMode.MICRO_LIVE,
        ExecutionMode.LIVE,
    ]
    idx = order.index(mode) + 1
    return order[idx] if idx < len(order) else None


def assess(
    evidence: PromotionEvidence, criteria: PromotionCriteria | None = None
) -> PromotionAssessment:
    """Judge the evidence. NEVER promotes - see confirm_promotion.

    Every criterion is checked and every failure is named. Short-circuiting on
    the first failure would tell an operator to fix one thing, wait ten days,
    and discover the next one.
    """
    criteria = criteria or PromotionCriteria()
    target = next_mode(evidence.mode)
    if target is None:
        return PromotionAssessment(from_mode=evidence.mode, to_mode=None)

    unmet: list[str] = []

    if evidence.clean_days < criteria.required_clean_days:
        unmet.append(
            f"{evidence.clean_days} clean days of {criteria.required_clean_days} "
            f"(observed {evidence.days_observed}; a day with a demotion, kill "
            f"switch or staleness event is not clean)"
        )

    if evidence.trades < criteria.min_trades:
        unmet.append(
            f"{evidence.trades} trades of {criteria.min_trades} - below this a "
            f"win rate cannot be told from a coin flip"
        )

    if evidence.demotions > criteria.max_demotions:
        unmet.append(
            f"{evidence.demotions} demotion(s), limit {criteria.max_demotions}. "
            f"A desk that demoted itself is telling you something"
        )

    if evidence.kill_switches > 0:
        unmet.append(f"{evidence.kill_switches} kill switch event(s) - any is disqualifying")

    if evidence.max_drawdown_pct > criteria.max_drawdown_pct:
        unmet.append(
            f"max drawdown {evidence.max_drawdown_pct:.1f}% exceeds "
            f"{criteria.max_drawdown_pct:.1f}%"
        )

    if criteria.require_positive_expectancy and evidence.net_pnl <= 0:
        unmet.append(f"net PnL {evidence.net_pnl:+} is not positive")

    # Real money is a different question from more of the same. Crossing into
    # micro_live is where a mistake stops being theoretical, so it is called
    # out as its own line rather than folded into the summary.
    if target.risks_real_money and not evidence.mode.risks_real_money:
        unmet.append(
            "CROSSING INTO REAL MONEY: this promotion moves from simulated to "
            "real capital. Confirm deliberately, not as a routine step"
        )

    return PromotionAssessment(from_mode=evidence.mode, to_mode=target, unmet=unmet)


class PromotionRefused(RuntimeError):  # noqa: N818 - a refusal, not an error condition
    """The gate said no, or nobody signed for it."""


def confirm_promotion(assessment: PromotionAssessment, *, confirmed_by: str) -> ExecutionMode:
    """The ONLY way a mode goes up. Requires a named human.

    `confirmed_by` is not decorative: it is written to `mode_transitions`, and
    the schema independently refuses a promoted row without it. An empty string
    is rejected here so the failure happens at the call site rather than as a
    constraint violation three layers down.
    """
    if not confirmed_by.strip():
        msg = (
            "promotion requires a named human. The database refuses a promoted "
            "row with a null confirmer, and so does this."
        )
        raise PromotionRefused(msg)

    if assessment.to_mode is None:
        msg = f"{assessment.from_mode.value} is already the ceiling"
        raise PromotionRefused(msg)

    if not assessment.ready:
        msg = (
            f"gate not met, refusing to promote {assessment.from_mode.value} -> "
            f"{assessment.to_mode.value}: {'; '.join(assessment.unmet)}"
        )
        raise PromotionRefused(msg)

    return assessment.to_mode
