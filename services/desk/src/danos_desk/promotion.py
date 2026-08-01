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

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from danos_contracts import ExecutionMode

# The PRD's proving clock. CLEAN trading days, not calendar days.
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

    A CRITERION SET TO None IS NOT CHECKED. A criterion set to a number and
    NOT MEASURED is UNMET - see `assess`. Those two must never collapse into
    each other: "we do not require a Sharpe here" and "we require one and have
    not computed it" produce the same `None` on the evidence side and opposite
    answers about whether real money is at stake.
    """

    required_clean_days: int = DEFAULT_REQUIRED_CLEAN_DAYS
    min_trades: int = DEFAULT_MIN_TRADES
    max_demotions: int = 0
    max_drawdown_pct: float = 10.0
    require_positive_expectancy: bool = True
    min_sharpe: float | None = None
    max_median_slippage_bps: float | None = None
    # Shadow places no orders, so counting trades there is a gate that can
    # never open - the same shape of bug as filing the real-money crossing
    # under `unmet`. Shadow is judged on SIGNALS.
    counts_signals: bool = False

    def __post_init__(self) -> None:
        if self.required_clean_days < 1:
            msg = "required_clean_days must be at least 1"
            raise ValueError(msg)
        if self.min_trades < 1:
            msg = "min_trades must be at least 1"
            raise ValueError(msg)


# PRD §499, one gate per transition. A single flat gate applied to every step
# is wrong in both directions at once: far too strict for shadow -> paper,
# which places no orders at all, and far too loose for demo -> micro_live,
# which is the step that reaches a bank account.
CRITERIA_BY_MODE: dict[ExecutionMode, PromotionCriteria] = {
    # ≥100 signals, 7 days continuous uptime, zero unhandled exceptions.
    ExecutionMode.SHADOW: PromotionCriteria(
        required_clean_days=7,
        min_trades=100,
        counts_signals=True,
        # Shadow takes no positions, so it has no drawdown and no expectancy.
        # Requiring either would be requiring evidence the mode cannot produce.
        max_drawdown_pct=100.0,
        require_positive_expectancy=False,
    ),
    # ≥200 simulated trades, Sharpe ≥ 1.0, max DD ≤ 10%, expectancy > 0.
    ExecutionMode.PAPER: PromotionCriteria(
        required_clean_days=10,
        min_trades=200,
        min_sharpe=1.0,
        max_drawdown_pct=10.0,
    ),
    # ≥200 demo trades over ≥30 days, Sharpe ≥ 1.0, max DD ≤ 8%,
    # median slippage ≤ 3 bps. THE STEP THAT REACHES REAL MONEY.
    ExecutionMode.DEMO: PromotionCriteria(
        required_clean_days=30,
        min_trades=200,
        min_sharpe=1.0,
        max_drawdown_pct=8.0,
        max_median_slippage_bps=3.0,
    ),
    # ≥100 live trades, Sharpe ≥ 0.8, max DD ≤ 8%, slippage ≤ 1.5× the demo
    # baseline of 3 bps.
    ExecutionMode.MICRO_LIVE: PromotionCriteria(
        required_clean_days=30,
        min_trades=100,
        min_sharpe=0.8,
        max_drawdown_pct=8.0,
        max_median_slippage_bps=4.5,
    ),
}


def criteria_for(mode: ExecutionMode) -> PromotionCriteria:
    """The gate OUT of `mode`.

    KeyError is impossible for a real transition: LIVE is the ceiling and
    `assess` returns before reaching here. A default would be worse than a
    crash - it would silently apply the loosest gate in the file to a mode
    somebody added later.
    """
    return CRITERIA_BY_MODE[mode]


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
    # Signals reaching a decision. The only volume shadow produces.
    signals: int = 0
    # None means NOT MEASURED, never "fine". If a criterion asks for one of
    # these and it is None, the criterion is UNMET.
    sharpe: float | None = None
    median_slippage_bps: float | None = None

    def __post_init__(self) -> None:
        if self.clean_days > self.days_observed:
            msg = "clean_days cannot exceed days_observed"
            raise ValueError(msg)


# The acknowledgement key for the one step that stops being theoretical.
CROSSING_INTO_REAL_MONEY = "crossing_into_real_money"


@dataclass(frozen=True, slots=True)
class PromotionAssessment:
    """Two lists, and the difference between them is load-bearing.

    `unmet` is EVIDENCE THAT IS MISSING. No human can sign it away; the only
    way past it is to change what happened or change the criteria, and both of
    those leave a trace.

    `acknowledgements` are things a human must NAME OUT LOUD before the step
    happens. They are not failures. Crossing from simulated to real capital is
    the example this exists for: it is never routine, and it is also not a
    deficiency that waiting another week would cure.

    They were the same list once, and that was a quiet bug: with the real-money
    line filed under `unmet`, `ready` was permanently false for demo ->
    micro_live and `confirm_promotion` refused it forever. The system could not
    reach real money by ANY path - which reads as caution and is really a
    promotion gate that does not work.
    """

    from_mode: ExecutionMode
    to_mode: ExecutionMode | None
    unmet: list[str] = field(default_factory=list)
    acknowledgements: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """The EVIDENCE is sufficient. Never 'ready to act on its own': a step
        with outstanding acknowledgements is still ready in this sense, and
        confirm_promotion is still going to demand them by name."""
        return self.to_mode is not None and not self.unmet

    def summary(self) -> str:
        if self.to_mode is None:
            return f"{self.from_mode.value} is the ceiling; there is nothing above it"
        if self.unmet:
            return (
                f"NOT READY to promote {self.from_mode.value} -> {self.to_mode.value}. "
                f"Unmet: {'; '.join(self.unmet)}"
            )
        base = (
            f"Ready for REVIEW: {self.from_mode.value} -> {self.to_mode.value}. "
            f"A human must confirm; this is a recommendation, not a decision."
        )
        if CROSSING_INTO_REAL_MONEY in self.acknowledgements:
            return (
                base + " CROSSING INTO REAL MONEY: this moves from simulated to "
                "real capital and must be acknowledged deliberately."
            )
        return base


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
    target = next_mode(evidence.mode)
    if target is None:
        return PromotionAssessment(from_mode=evidence.mode, to_mode=None)

    # The gate for THIS transition, not one flat gate for all of them. An
    # explicit `criteria` still wins, so a test can tighten or loosen a single
    # step without editing the table.
    criteria = criteria or criteria_for(evidence.mode)

    unmet: list[str] = []

    if evidence.clean_days < criteria.required_clean_days:
        unmet.append(
            f"{evidence.clean_days} clean days of {criteria.required_clean_days} "
            f"(observed {evidence.days_observed}; a day with a demotion, kill "
            f"switch or staleness event is not clean)"
        )

    # Shadow places no orders, so it is judged on signals. Counting trades
    # there would be a gate that can never open however well it performed.
    volume = evidence.signals if criteria.counts_signals else evidence.trades
    noun = "signals" if criteria.counts_signals else "trades"
    if volume < criteria.min_trades:
        unmet.append(
            f"{volume} {noun} of {criteria.min_trades} - below this a "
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

    # A REQUIRED CRITERION WE HAVE NOT MEASURED IS UNMET, NOT SATISFIED.
    #
    # The natural way to write these is `if evidence.sharpe is not None and
    # evidence.sharpe < criteria.min_sharpe`, which reads as caution and does
    # the opposite: a Sharpe that was never computed skips the check entirely
    # and the gate opens on evidence nobody produced. That is the same failure
    # as a healthcheck that passes because the probe did not run.
    if criteria.min_sharpe is not None:
        if evidence.sharpe is None:
            unmet.append(
                f"Sharpe is required (>= {criteria.min_sharpe:.1f}) and has not been "
                f"measured - not measured is not the same as met"
            )
        elif evidence.sharpe < criteria.min_sharpe:
            unmet.append(
                f"Sharpe {evidence.sharpe:.2f} is below {criteria.min_sharpe:.1f}"
            )

    if criteria.max_median_slippage_bps is not None:
        if evidence.median_slippage_bps is None:
            unmet.append(
                f"median slippage is required (<= {criteria.max_median_slippage_bps:.1f} "
                f"bps) and has not been measured"
            )
        elif evidence.median_slippage_bps > criteria.max_median_slippage_bps:
            unmet.append(
                f"median slippage {evidence.median_slippage_bps:.1f} bps exceeds "
                f"{criteria.max_median_slippage_bps:.1f} bps - the venue is taking "
                f"more than the edge assumed"
            )

    # Real money is a different question from more of the same. Crossing into
    # micro_live is where a mistake stops being theoretical - so it is an
    # ACKNOWLEDGEMENT, not an unmet criterion. Filing it under `unmet` made it
    # unsatisfiable: no amount of clean trading removes it, so the step could
    # never be confirmed at all.
    acknowledgements: list[str] = []
    if target.risks_real_money and not evidence.mode.risks_real_money:
        acknowledgements.append(CROSSING_INTO_REAL_MONEY)

    return PromotionAssessment(
        from_mode=evidence.mode,
        to_mode=target,
        unmet=unmet,
        acknowledgements=acknowledgements,
    )


class PromotionRefused(RuntimeError):  # noqa: N818 - a refusal, not an error condition
    """The gate said no, or nobody signed for it."""


def confirm_promotion(
    assessment: PromotionAssessment,
    *,
    confirmed_by: str,
    acknowledged: Sequence[str] = (),
) -> ExecutionMode:
    """The ONLY way a mode goes up. Requires a named human.

    `confirmed_by` is not decorative: it is written to `mode_transitions`, and
    the schema independently refuses a promoted row without it. An empty string
    is rejected here so the failure happens at the call site rather than as a
    constraint violation three layers down.

    `acknowledged` must name every acknowledgement the assessment raised. A
    caller that passes `acknowledged=assessment.acknowledgements` has defeated
    the point - the value has to come from the human, which is why the admin
    page sends the keys the OPERATOR ticked and not the ones the page was told
    about.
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

    missing = [a for a in assessment.acknowledgements if a not in set(acknowledged)]
    if missing:
        msg = (
            f"refusing to promote {assessment.from_mode.value} -> "
            f"{assessment.to_mode.value}: not acknowledged: {', '.join(missing)}"
        )
        raise PromotionRefused(msg)

    return assessment.to_mode
