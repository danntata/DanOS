"""Which stages a trace reached, and which it did not.

SERVER-SIDE, NOT IN THE BROWSER. Deciding whether a chain ended or merely
stopped is a judgement about the system, not a presentation detail - and the
same judgement has to hold for `danos trace` in a terminal, for this screen,
and for anything that reads the API later. Computed in the browser it could
only be tested by driving a browser, which is why a mutation that stopped
drawing the gaps entirely passed the suite.

THE DISTINCTION THIS MODULE EXISTS FOR: a REJECTED order is a COMPLETE
decision. The desk decided not to trade and recorded why. Listing what "would"
have come next would invent a failure in the one place the machine worked. A
chain that simply stops - no rejection, no staleness, no fill - is the one
worth flagging, and it is the usual reason anyone opens a trace.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# The chain in the order it must occur, with what each stage is for. The text
# is shown to a human staring at a gap, so it says what would have been there
# rather than repeating the event name.
CHAIN: tuple[tuple[str, str, str], ...] = (
    ("market.snapshot.v1", "Snapshot", "bars fetched and stored"),
    ("forecast.kronos.v1", "Forecast", "the quantitative half"),
    ("debate.verdict.v1", "Debate", "the narrative half"),
    ("consensus.score.v1", "Consensus", "the decision"),
    ("order.intent.v1", "Intent", "what the desk wanted to do"),
    ("order.validated.v1", "Validated", "the mandate allowed it"),
    ("fill.v1", "Fill", "the venue executed it"),
)

# Events that END a chain legitimately. Their presence means the absence of
# everything after them is an outcome, not a gap.
TERMINAL: frozenset[str] = frozenset({"order.rejected.v1", "market.stale.v1"})


@dataclass(frozen=True, slots=True)
class Timeline:
    events: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, str]] = field(default_factory=list)
    terminated_by: str | None = None

    @property
    def complete(self) -> bool:
        """Reached a fill, or ended on a recorded outcome. NOT the same as
        'nothing is missing' - a rejection is complete with four stages
        absent."""
        return self.terminated_by is not None or not self.missing


def build_timeline(events: list[dict[str, Any]]) -> Timeline:
    """Split a trace into what happened and what did not.

    `missing` is EMPTY when the chain terminated, because after a rejection
    there is nothing that should have followed.
    """
    if not events:
        return Timeline()

    # The FIRST terminator in time, not the first alphabetically. Events
    # arrive time-ordered, so this is the thing that actually ended the chain -
    # and it is deterministic, where `next(...)` over a set is not. A screen
    # that changes its explanation on refresh is one nobody trusts.
    terminal = next((e["event"] for e in events if e.get("event") in TERMINAL), None)

    seen = {e.get("event") for e in events}
    missing: list[dict[str, str]] = []
    if terminal is None:
        missing = [
            {"event": event, "label": label, "why": why}
            for event, label, why in CHAIN
            if event not in seen
        ]

    return Timeline(events=events, missing=missing, terminated_by=terminal)
