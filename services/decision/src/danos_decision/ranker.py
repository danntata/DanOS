"""The ranker. Decides who is worth thinking hard about.

Kronos runs on EVERY symbol every cycle - cheap, CPU-only, no tokens. The ranker
then orders those forecasts by edge and hands only the top N to the council.
That inversion is what makes the economics work: the expensive step runs on the
few candidates the cheap step already liked.

TOP-N IS NOT A CONSTANT. It is whatever the remaining daily budget still affords:

    09:00  budget full      ──► top 8 debated
    14:00  budget 40% left  ──► top 3 debated
    16:00  budget spent     ──► top 0, kronos-only, alert

So the funnel TAPERS through the day rather than running at full width and then
stopping dead at 2pm. A trader who gets eight opinions in the morning and none
after lunch is worse off than one who gets a steady, honest few.

There is also a floor: a candidate whose edge is below the threshold is not
debated even when budget is abundant. Spending tokens on a coin flip because
you happen to have money left is not thrift, it is noise with a receipt.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from danos_contracts.events import KronosForecast

log = logging.getLogger("danos.decision.ranker")


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    forecast: KronosForecast
    rank: int
    edge_score: float
    will_debate: bool
    reason: str

    @property
    def symbol(self) -> str:
        return self.forecast.symbol


@dataclass(frozen=True, slots=True)
class RankingPolicy:
    """What the ranker may do. NOT what a debate costs - the governor owns that
    number, and duplicating it here would let the two drift into disagreeing
    about how many debates are affordable."""

    min_edge_score: float
    max_debates_per_cycle: int

    def __post_init__(self) -> None:
        if self.min_edge_score < 0:
            msg = "min_edge_score cannot be negative"
            raise ValueError(msg)
        if self.max_debates_per_cycle < 0:
            msg = "max_debates_per_cycle cannot be negative"
            raise ValueError(msg)


def rank(
    forecasts: list[KronosForecast],
    policy: RankingPolicy,
    *,
    affordable_debates: int,
) -> list[RankedCandidate]:
    """Order by edge, then cut to whatever the budget and policy allow.

    `affordable_debates` comes from the governor. Passing it in rather than
    reaching for the governor keeps this function pure and lets a test drive
    the exact budget state it wants to examine.
    """
    if affordable_debates < 0:
        msg = "affordable_debates cannot be negative"
        raise ValueError(msg)

    ordered = sorted(forecasts, key=lambda f: f.edge_score, reverse=True)
    budget_slots = min(policy.max_debates_per_cycle, affordable_debates)

    out: list[RankedCandidate] = []
    granted = 0
    for i, f in enumerate(ordered, start=1):
        if f.edge_score < policy.min_edge_score:
            reason = (
                f"edge {f.edge_score:.4f} below the {policy.min_edge_score} floor - "
                f"not worth tokens at any budget"
            )
            debate = False
        elif granted >= budget_slots:
            if affordable_debates <= policy.max_debates_per_cycle:
                reason = f"budget affords {affordable_debates} debate(s) this cycle"
            else:
                reason = f"policy caps this cycle at {policy.max_debates_per_cycle}"
            debate = False
        else:
            reason = "top candidate within budget"
            debate = True
            granted += 1

        out.append(
            RankedCandidate(
                forecast=f, rank=i, edge_score=f.edge_score, will_debate=debate, reason=reason
            )
        )

    if budget_slots == 0 and ordered:
        log.warning(
            "no debates affordable this cycle; %s candidate(s) degrade to kronos-only",
            len(ordered),
        )
    return out


def debated(candidates: list[RankedCandidate]) -> list[RankedCandidate]:
    return [c for c in candidates if c.will_debate]


def kronos_only(candidates: list[RankedCandidate]) -> list[RankedCandidate]:
    """Candidates that will reach the desk with no narrative check.

    These are NOT discarded. They still produce a consensus - just a
    single-epistemology one - and the mandate decides whether that is
    tradeable. Dropping them silently would hide the degradation.
    """
    return [c for c in candidates if not c.will_debate]
