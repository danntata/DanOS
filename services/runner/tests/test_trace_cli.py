"""`danos trace <trace_id>`.

The tool exists for the moment something did NOT happen, so most of these are
about the chain that stops early rather than the one that completes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from danos_runner.trace_cli import main, render, summarise

T0 = datetime(2026, 8, 1, 21, 17, 31, tzinfo=UTC)


def ev(event: str, *, at: int = 0, producer: str = "data@0.1.0", **payload: Any) -> dict[str, Any]:
    payload.setdefault("symbol", "XAUUSD")
    return {
        "ts": T0 + timedelta(seconds=at),
        "event": event,
        "producer": producer,
        "payload": payload,
    }


FULL_CHAIN = [
    ev("market.snapshot.v1", bar_count=300, timeframe="5m", last_close="4051.11"),
    ev("forecast.kronos.v1", at=36, producer="forecast@0.1.0",
       p50="4058.20", direction_prob_up=0.78, dispersion=0.019, sample_count=30),
    ev("consensus.score.v1", at=54, producer="runner@0.1.0",
       outcome="agreement", action="buy", confidence=0.9, size_multiplier=1.0),
]


class TestItShowsTheChain:
    def test_the_header_counts_events_and_elapsed_time(self) -> None:
        out = render("t-1", FULL_CHAIN)
        assert "XAUUSD" in out
        assert "3 events" in out
        assert "54s" in out

    def test_every_event_appears_in_time_order(self) -> None:
        out = render("t-1", FULL_CHAIN)
        positions = [
            out.index("market.snapshot.v1"),
            out.index("forecast.kronos.v1"),
            out.index("consensus.score.v1"),
        ]
        assert positions == sorted(positions)

    def test_gaps_between_stages_are_shown_as_deltas(self) -> None:
        """The gap between stages is what you are reading for. Six absolute
        timestamps make you do the subtraction yourself."""
        out = render("t-1", FULL_CHAIN)
        assert "21:17:31" in out  # the first, absolute
        assert "+36s" in out
        assert "+18s" in out


class TestAChainThatStopsIsTheFinding:
    def test_it_names_what_would_have_come_next(self) -> None:
        """The most common reason to open this tool is that something did not
        happen. "It ends at consensus" is only useful if you can see what was
        supposed to follow."""
        out = render("t-1", FULL_CHAIN)
        assert "chain stops at consensus.score.v1" in out
        assert "order.intent.v1" in out

    def test_a_rejection_is_not_reported_as_an_unfinished_chain(self) -> None:
        """A refused order is a COMPLETE decision. Telling an operator the
        chain "stopped" would send them looking for a bug in the place the
        system worked."""
        rows = [
            *FULL_CHAIN,
            ev("order.intent.v1", at=55, producer="desk@0.1.0", side="buy", volume="0.01"),
            ev("order.rejected.v1", at=56, producer="desk@0.1.0",
               reason="EXPOSURE_CAP_REACHED", detail="2 of 2 positions open"),
        ]
        out = render("t-1", rows)
        assert "chain stops at" not in out
        assert "EXPOSURE_CAP_REACHED" in out

    def test_a_complete_chain_says_nothing_about_stopping(self) -> None:
        rows = [
            *FULL_CHAIN,
            ev("order.intent.v1", at=55, producer="desk@0.1.0", side="buy", volume="0.01"),
            ev("order.validated.v1", at=56, producer="desk@0.1.0", side="buy", volume="0.01"),
            ev("fill.v1", at=57, producer="desk@0.1.0", volume="0.01",
               fill_price="4051.30", expected_price="4051.11", slippage_bps=0.5),
        ]
        assert "chain stops at" not in render("t-1", rows)


class TestAnEmptyTraceExplainsItself:
    def test_it_does_not_print_an_empty_chain(self) -> None:
        """A blank response reads as "nothing went wrong". The far more likely
        truth is a mistyped or truncated id."""
        out = render("nope", [])
        assert "no events" in out
        assert "nope" in out

    def test_it_says_where_to_find_a_real_one(self) -> None:
        out = render("nope", [])
        assert "per SYMBOL per tick" in out
        assert "events" in out

    def test_an_empty_trace_exits_nonzero(self, monkeypatch: Any) -> None:
        """So a script can branch on it, and so a typo in a runbook is loud."""
        async def nothing(dsn: str, trace_id: str) -> list[dict[str, Any]]:
            return []

        monkeypatch.setattr("danos_runner.trace_cli.fetch", nothing)
        assert main(["t-1", "--dsn", "postgresql://x/y"]) == 1

    def test_the_json_output_ALSO_exits_nonzero_when_empty(
        self, monkeypatch: Any
    ) -> None:
        """The --json branch has its own exit and its own chance to get this
        wrong - and it is the branch a script actually uses, so a zero here
        would be a monitoring check that silently always passes."""
        async def nothing(dsn: str, trace_id: str) -> list[dict[str, Any]]:
            return []

        monkeypatch.setattr("danos_runner.trace_cli.fetch", nothing)
        assert main(["t-1", "--dsn", "postgresql://x/y", "--json"]) == 1

    def test_json_output_is_parseable(self, monkeypatch: Any, capsys: Any) -> None:
        import json as _json

        async def some(dsn: str, trace_id: str) -> list[dict[str, Any]]:
            return FULL_CHAIN

        monkeypatch.setattr("danos_runner.trace_cli.fetch", some)
        assert main(["t-1", "--dsn", "postgresql://x/y", "--json"]) == 0
        assert len(_json.loads(capsys.readouterr().out)) == 3


class TestSummaries:
    def test_a_veto_reason_is_shown_not_just_the_outcome(self) -> None:
        """DIVERGENCE alone tells you it was refused. The reason tells you
        whether to trust the refusal."""
        line = summarise(
            "consensus.score.v1",
            {"outcome": "divergence", "action": None, "confidence": 0.4,
             "size_multiplier": 0.0, "veto_reason": "narrative says sell, kronos says buy"},
        )
        assert "DIVERGENCE" in line
        assert "narrative says sell" in line

    def test_a_fill_shows_expected_against_actual(self) -> None:
        """Slippage is a difference the operator can check, not a number the
        desk asserts."""
        line = summarise(
            "fill.v1",
            {"volume": "0.01", "fill_price": "4051.30",
             "expected_price": "4051.11", "slippage_bps": 0.47},
        )
        assert "4051.30" in line
        assert "4051.11" in line

    def test_an_unknown_event_shows_its_payload_rather_than_nothing(self) -> None:
        """A new event type must not become invisible in the forensic view -
        that is the one place a gap is most expensive."""
        line = summarise("something.new.v1", {"symbol": "XAUUSD", "surprising": 42})
        assert "surprising" in line

    def test_a_missing_field_renders_a_placeholder_not_a_crash(self) -> None:
        """Old events predate new fields. A traceback here would mean the
        forensic tool fails exactly on the historical data it exists for."""
        assert summarise("forecast.kronos.v1", {"symbol": "XAUUSD"})
        assert summarise("market.snapshot.v1", {})


class TestNoDatabaseIsAnError:
    def test_a_missing_dsn_refuses_rather_than_guessing(
        self, monkeypatch: Any, capsys: Any
    ) -> None:
        """A default localhost DSN would connect to whatever happens to be on
        5432 and report "no events" for a trace that exists."""
        monkeypatch.delenv("DANOS_DB_URL", raising=False)
        assert main(["t-1"]) == 2
        assert "no database" in capsys.readouterr().err
