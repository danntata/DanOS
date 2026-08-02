"""Which stages a trace reached, and which it did not.

The distinction this module exists for: a REJECTED order is a COMPLETE
decision. Reporting it as a chain that stopped short would send someone
hunting a bug in the one place the machine worked.
"""

from __future__ import annotations

from typing import Any

from danos_dashboard.timeline import CHAIN, TERMINAL, build_timeline


def ev(event: str, **payload: Any) -> dict[str, Any]:
    return {"ts": "2026-08-02T00:00:00+00:00", "event": event,
            "producer": "test", "payload": payload}


FULL = [
    ev("market.snapshot.v1"), ev("forecast.kronos.v1"), ev("debate.verdict.v1"),
    ev("consensus.score.v1"), ev("order.intent.v1"), ev("order.validated.v1"),
    ev("fill.v1"),
]


class TestAChainThatStops:
    def test_the_missing_stages_are_named(self) -> None:
        line = build_timeline([ev("market.snapshot.v1"), ev("forecast.kronos.v1")])
        names = {m["event"] for m in line.missing}
        assert "consensus.score.v1" in names
        assert "fill.v1" in names

    def test_each_gap_says_what_it_would_have_been(self) -> None:
        """A human staring at a gap needs the purpose, not the event name
        repeated back."""
        line = build_timeline([ev("market.snapshot.v1")])
        gap = next(m for m in line.missing if m["event"] == "consensus.score.v1")
        assert gap["label"] == "Consensus"
        assert gap["why"]

    def test_a_stopped_chain_is_not_complete(self) -> None:
        assert build_timeline([ev("market.snapshot.v1")]).complete is False


class TestARejectionIsAnEnding:
    def test_nothing_is_reported_missing_after_a_rejection(self) -> None:
        """THE POINT. The desk decided not to trade and said why. Listing the
        fill it never made as 'missing' invents a failure."""
        line = build_timeline([
            ev("market.snapshot.v1"), ev("forecast.kronos.v1"),
            ev("consensus.score.v1"), ev("order.intent.v1"),
            ev("order.rejected.v1", reason="EXPOSURE_CAP_REACHED"),
        ])
        assert line.missing == []
        assert line.terminated_by == "order.rejected.v1"
        assert line.complete is True

    def test_staleness_also_ends_a_chain(self) -> None:
        """No forecast means no decision to make. The stages after it are not
        missing - they were never due."""
        line = build_timeline([ev("market.snapshot.v1"), ev("market.stale.v1")])
        assert line.missing == []
        assert line.terminated_by == "market.stale.v1"

    def test_the_FIRST_terminator_in_time_is_the_one_reported(self) -> None:
        """Not the first alphabetically. Events arrive time-ordered, so the
        first terminator is the thing that actually ended the chain - and it is
        deterministic, where `next(...)` over a set is not. A screen that
        changes its explanation on refresh is one nobody trusts.

        Asserted as a CONCRETE value in both orders: comparing the function
        against itself passes whatever it returns."""
        stale_first = [ev("market.stale.v1"), ev("order.rejected.v1")]
        reject_first = [ev("order.rejected.v1"), ev("market.stale.v1")]

        assert build_timeline(stale_first).terminated_by == "market.stale.v1"
        assert build_timeline(reject_first).terminated_by == "order.rejected.v1"


class TestACompleteChain:
    def test_a_fill_leaves_nothing_missing(self) -> None:
        line = build_timeline(FULL)
        assert line.missing == []
        assert line.complete is True

    def test_it_is_complete_without_a_terminal_event(self) -> None:
        """A fill is the happy ending; it is not in TERMINAL because nothing
        follows it to be absent."""
        assert build_timeline(FULL).terminated_by is None
        assert build_timeline(FULL).complete is True


class TestAnEmptyTrace:
    def test_it_reports_nothing_rather_than_every_stage_missing(self) -> None:
        """An unknown id is not a decision that failed at stage one - it is a
        typo, and listing seven missing stages would describe a run that never
        started as one that broke."""
        line = build_timeline([])
        assert line.events == []
        assert line.missing == []


class TestTheChainItself:
    def test_the_debate_is_in_it(self) -> None:
        """DESIGN.md §4 names the debate transcript as a stage. It was absent
        from the chain for as long as nothing wrote it."""
        assert any(e == "debate.verdict.v1" for e, _, _ in CHAIN)

    def test_a_fill_is_not_a_terminator(self) -> None:
        """It ends the chain by being last, not by cutting it short."""
        assert "fill.v1" not in TERMINAL
