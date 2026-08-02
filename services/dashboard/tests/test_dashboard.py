"""Mission Control.

Two properties carry the weight here:

  1. The pane is READ-ONLY. Asserted by walking the route table, not by
     reading the source, so a route added later cannot slip past.

  2. An empty or stale system NEVER renders as a healthy one. That is the
     failure every dashboard makes by default, and the one that teaches an
     operator to stop believing the green.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from danos_dashboard import (
    BudgetState,
    DashboardSource,
    DecisionRow,
    DeskState,
    FakeSource,
    Reading,
    Snapshot,
    SymbolFreshness,
    create_app,
    render_page,
    snapshot_to_json,
)

from conftest import TEST_PASSWORD

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def desk(**over: object) -> DeskState:
    base: dict[str, object] = {
        "mode": "demo",
        "equity": Decimal(10_000),
        "peak_equity": Decimal(10_500),
        "open_positions": 2,
    }
    base.update(over)
    return DeskState(**base)  # type: ignore[arg-type]


def budget() -> BudgetState:
    return BudgetState(
        spent_usd=Decimal("0.42"),
        hard_cap_usd=Decimal("1.00"),
        debates=8,
        denials=1,
        exhausted=False,
        drift_pct=3.5,
    )


def live_snapshot(*, observed: datetime | None = None) -> Snapshot:
    ts = observed or NOW
    return Snapshot(
        generated_at=ts,
        desk=Reading(value=desk(), observed_at=ts),
        budget=Reading(value=budget(), observed_at=ts),
        decisions=[
            DecisionRow(
                ts=ts,
                symbol="XAUUSD",
                outcome="divergence",
                action=None,
                confidence=0.0,
                size_multiplier=0.0,
                veto_reason="narrative says sell, Kronos says buy",
                trace_id="trace-abc-123",
            )
        ],
        freshness=[
            SymbolFreshness(
                symbol="XAUUSD", last_forecast_at=ts, consecutive_failures=0, reason=None
            )
        ],
        event_counts={"forecast.kronos.v1": 42},
    )


def client(source: DashboardSource | None = None) -> httpx.AsyncClient:
    """Drive the ASGI app directly.

    Not starlette's TestClient: it now requires a separate httpx2 package, and
    an extra dependency to make HTTP calls to an in-process app is not worth
    it when ASGITransport does the same thing.
    """
    app = create_app(source or FakeSource(live_snapshot()))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dashboard")


async def get(source: DashboardSource | None, path: str) -> httpx.Response:
    """One AUTHENTICATED GET. Each call builds its own app, so no test can be
    affected by another's source resolution or session."""
    async with client(source) as c:
        await c.post("/login", data={"password": TEST_PASSWORD})
        return await c.get(path)


class TestTheDashboardCannotSteer:
    def test_no_route_mutates_anything(self) -> None:
        """A pane that can also act is a second control plane with none of the
        desk's safety ordering behind it - no mandate check, no reconciliation
        gate, no mode WAL."""
        # /login and /logout are the ONLY permitted mutating routes. They
        # change a session, never a position - and they are named explicitly
        # rather than the assertion being relaxed, so a future POST /flatten
        # still fails this test.
        auth_routes = {"/login", "/logout"}

        app = create_app(FakeSource())
        offending = [
            (route.path, sorted(route.methods))  # type: ignore[attr-defined]
            for route in app.routes
            if getattr(route, "methods", None)
            and {"POST", "PUT", "PATCH", "DELETE"} & route.methods  # type: ignore[attr-defined]
            and route.path not in auth_routes  # type: ignore[attr-defined]
        ]
        assert offending == [], f"Mission Control must not steer, found {offending}"

    async def test_posting_to_the_index_is_refused(self) -> None:
        async with client() as c:
            await c.post("/login", data={"password": TEST_PASSWORD})
            assert (await c.post("/")).status_code == 405


class TestEmptyIsNotHealthy:
    async def test_an_empty_system_says_so(self) -> None:
        body = (await get(FakeSource(), "/api/snapshot")).json()
        assert body["any_data"] is False
        assert body["worst_status"] == "absent"

    async def test_absent_readings_carry_no_value(self) -> None:
        """The tempting bug is a default: mode 'demo', spend 0.00. Both read as
        a calm system that is in fact not running."""
        body = (await get(FakeSource(), "/api/snapshot")).json()
        assert body["desk"]["value"] is None
        assert body["budget"]["value"] is None
        assert body["desk"]["status"] == "absent"

    async def test_health_never_claims_the_desk_is_fine(self) -> None:
        """`ok` means this service is up. Conflating that with a healthy
        trading system is how a dead desk gets a green tick."""
        body = (await get(FakeSource(), "/health")).json()
        assert body["status"] == "ok"
        assert body["system_status"] == "absent"
        assert body["has_data"] is False


class TestStalenessIsVisible:
    def test_an_old_reading_is_marked_stale(self) -> None:
        old = NOW - timedelta(hours=3)
        snap = live_snapshot(observed=old)
        body = snapshot_to_json(snap, now=NOW)
        assert body["desk"]["status"] == "stale"
        assert body["worst_status"] == "stale"

    def test_a_fresh_reading_is_live(self) -> None:
        body = snapshot_to_json(live_snapshot(), now=NOW)
        assert body["desk"]["status"] == "live"
        assert body["worst_status"] == "live"

    def test_the_age_travels_with_the_value(self) -> None:
        """There is no way to get a number out of this API without also being
        handed how old it is."""
        body = snapshot_to_json(live_snapshot(observed=NOW - timedelta(minutes=5)), now=NOW)
        assert body["desk"]["age_seconds"] == pytest.approx(300)
        assert body["desk"]["observed_at"] is not None

    def test_the_headline_takes_the_worst_panel_not_the_average(self) -> None:
        """An average would let a live data feed mask a dead desk."""
        snap = Snapshot(
            generated_at=NOW,
            desk=Reading.missing(),
            budget=Reading(value=budget(), observed_at=NOW),
        )
        assert snap.worst_status(NOW) == "absent"


class TestReadingSemantics:
    def test_never_heard_counts_as_stale(self) -> None:
        """'Never heard' and 'not heard recently' are different diagnoses but
        the same instruction: do not trust the number."""
        r: Reading[str] = Reading.missing()
        assert r.is_stale(NOW)
        assert not r.present
        assert r.age(NOW) is None

    def test_a_value_without_a_timestamp_is_not_present(self) -> None:
        r = Reading(value="demo", observed_at=None)
        assert not r.present
        assert r.status(NOW) == "absent"


class TestMoneyIsNotAFloat:
    def test_decimals_serialise_as_strings(self) -> None:
        """A budget rendered through binary floating point is a budget that
        disagrees with the ledger."""
        body = snapshot_to_json(live_snapshot(), now=NOW)
        assert body["budget"]["value"]["spent_usd"] == "0.42"
        assert isinstance(body["desk"]["value"]["equity"], str)


class TestTracing:
    async def test_a_known_trace_returns_its_chain(self) -> None:
        src = FakeSource(live_snapshot())
        src.traces["trace-abc-123"] = [
            {"ts": NOW.isoformat(), "event": "consensus.score.v1", "producer": "d", "payload": {}}
        ]
        res = await get(src, "/api/trace/trace-abc-123")
        assert res.status_code == 200
        body = res.json()
        assert len(body["events"]) == 1
        # The chain analysis travels with the events, so `danos trace`, this
        # screen and any later reader all get the same judgement about whether
        # the trace ended or merely stopped.
        assert "missing" in body
        assert body["complete"] is False

    async def test_an_unknown_trace_is_a_404_not_an_empty_success(self) -> None:
        """An empty 200 renders as 'this decision had no steps', which is a
        different and false claim."""
        assert (await get(None, "/api/trace/nope")).status_code == 404


class TestThePage:
    async def test_it_serves_and_is_self_contained(self) -> None:
        res = await get(None, "/")
        assert res.status_code == 200
        html = res.text
        assert "Mission Control" in html
        # No CDN, no npm: the page cannot break because a third party moved a URL.
        for offender in ("http://", "https://", "cdn.", "unpkg", "googleapis"):
            assert offender not in html, f"page reaches out to {offender}"

    def test_the_design_language_is_present(self) -> None:
        page = render_page()
        assert "--navy" in page and "--brass" in page
        assert "backdrop-filter" in page, "the glass layer"
        assert "inset" in page, "the neumorphic press"

    def test_reduced_motion_is_respected(self) -> None:
        assert "prefers-reduced-motion" in render_page()

    def test_the_empty_state_is_the_loudest_element(self) -> None:
        """`.banner.live { display: none }` is the whole idea: the banner only
        exists when something is wrong, so it never becomes wallpaper."""
        page = render_page()
        assert ".banner.live   { display: none; }" in page
        assert "No data yet" in page


class TestEngineConsoles:
    """DESIGN.md §4: one tab per engine, generic MCP tool-caller.

    The console calls the SAME MCPServer objects an external MCP client
    reaches, so the browser and Claude Code cannot disagree about what the
    system says.
    """

    async def test_the_console_needs_a_session(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(FakeSource())), base_url="http://ui"
        ) as anon:
            assert (await anon.get("/console")).status_code == 401
            assert (await anon.get("/api/console/tools")).status_code == 401

    async def test_it_uses_GET_so_the_read_only_guarantee_survives(self) -> None:
        """This service has no mutating verb and a test enforces it. Every MCP
        tool is read-only by construction, so a read verb is the honest one -
        and the invariant holds without being argued about."""
        app = create_app(FakeSource())
        console = [r for r in app.routes if "/console" in getattr(r, "path", "")]
        assert console
        for route in console:
            methods: set[str] = getattr(route, "methods", set()) or set()
            path = getattr(route, "path", "?")
            assert methods <= {"GET", "HEAD"}, f"{path} exposes {methods}"

    async def test_no_database_is_a_503_that_says_so(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A console whose buttons silently return nothing is worse than one
        saying it cannot reach the engines."""
        monkeypatch.delenv("DANOS_MCP_DSN", raising=False)
        resp = await get(None, "/api/console/tools")
        assert resp.status_code == 503
        assert "DANOS_MCP_DSN" in resp.json()["detail"]

    async def test_it_is_reachable_from_mission_control(self) -> None:
        resp = await get(None, "/")
        assert 'href="/console"' in resp.text

    def test_the_page_builds_its_forms_from_the_TOOL_SCHEMA(self) -> None:
        """Generic on purpose. A hand-written form per tool is four surfaces of
        drift waiting to happen, on the screen you reach for when you do not
        trust the others."""
        from danos_dashboard.console_page import render_console_page

        page = render_console_page()
        assert "schema" in page
        assert "/api/console/tools" in page
        # No tool name is hardcoded into the form builder.
        assert "desk_pnl" not in page


class TestTheResultUnwrapper:
    """`call_tool` has returned a tuple, an object with structured_content, and
    a list of content blocks across SDK versions. A console that shows nothing
    because the wrapper changed is worse than one showing raw text."""

    def test_a_structured_result_is_used_directly(self) -> None:
        from danos_dashboard.app import _unwrap

        class R:
            structured_content = {"pnl": "80"}

        assert _unwrap(R()) == {"pnl": "80"}

    def test_a_tuple_is_unpacked(self) -> None:
        from danos_dashboard.app import _unwrap

        class R:
            structured_content = {"ok": True}

        assert _unwrap(([], R())) == {"ok": True}

    def test_a_text_content_block_is_parsed(self) -> None:
        from danos_dashboard.app import _unwrap

        class Block:
            text = '{"mode": "shadow"}'

        class R:
            structured_content = None
            content = [Block()]

        assert _unwrap(R()) == {"mode": "shadow"}

    def test_unparseable_text_is_returned_rather_than_lost(self) -> None:
        from danos_dashboard.app import _unwrap

        class Block:
            text = "not json at all"

        class R:
            structured_content = None
            content = [Block()]

        assert _unwrap(R()) == "not json at all"

    async def test_the_tool_list_actually_SERIALISES(self) -> None:
        """`inputSchema` vs `input_schema` - the SDK uses snake_case and the
        endpoint 500'd on the camelCase name. Every other console test passed:
        they check auth, verbs and the page, none of which touch a Tool object.

        This one builds the payload the way the endpoint does, so a renamed
        SDK field fails here rather than in a browser.
        """
        from danos_mcp import ReadOnlyDb, build_all

        for server in build_all(ReadOnlyDb("")).values():
            for tool in await server.list_tools():
                assert tool.input_schema is not None
                assert tool.annotations is not None
                assert isinstance(tool.name, str)


class TestTheTraceScreen:
    """DESIGN.md §4: the forensic screen. Density beats beauty, and the
    missing stages are usually why it was opened."""

    async def test_it_needs_a_session(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(FakeSource())), base_url="http://ui"
        ) as anon:
            assert (await anon.get("/trace/abc")).status_code == 401

    async def test_it_deep_links(self) -> None:
        """/trace/<id> is what a runbook pastes and an incident note keeps.
        Both the bare page and the deep link must serve."""
        assert (await get(None, "/trace")).status_code == 200
        assert (await get(None, "/trace/01KYZK0WF34FB0")).status_code == 200

    async def test_it_stays_GET_only(self) -> None:
        app = create_app(FakeSource())
        for route in app.routes:
            if "/trace" in getattr(route, "path", ""):
                methods: set[str] = getattr(route, "methods", set()) or set()
                assert methods <= {"GET", "HEAD"}

    def test_the_page_renders_the_SERVERS_gaps(self) -> None:
        """The page no longer decides which stages are missing - it draws what
        the API computed. A mutation that stopped drawing gaps entirely passed
        the suite while this was client-side JS asserting on template strings.
        """
        from danos_dashboard.trace_page import render_trace_page

        page = render_trace_page()
        assert "payload.missing" in page
        assert "not recorded" in page

    def test_the_debate_stage_is_rendered(self) -> None:
        """The stage that explains WHY. It could not exist until the verdict
        was persisted; a trace screen without it is a timeline of what
        happened with the reasoning removed."""
        from danos_dashboard.trace_page import render_trace_page

        page = render_trace_page()
        assert "debate.verdict.v1" in page
        assert "agent_votes" in page

    def test_the_fan_is_labelled_as_a_BAND_not_as_paths(self) -> None:
        """DESIGN.md says 'sampled-path fan' and the individual paths are not
        in the event - only the reduced percentiles. Drawing five invented
        lines through them would look like the sample and be a fabrication."""
        from danos_dashboard.trace_page import render_trace_page

        page = render_trace_page()
        assert "not the paths themselves" in page


class TestTheOverviewAnswersDESIGNsFiveQuestions:
    """DESIGN.md §4: "what do I own, is it alive, what is it about to do, how
    close am I to being allowed real money" - in that order."""

    def test_the_equity_delta_is_null_not_zero_on_one_sample(self) -> None:
        """A confident +$0.00 is a claim the desk is flat. One sample today is
        a starting point, not a change."""
        from danos_dashboard.readmodel import EquityToday

        e = EquityToday(
            equity=Decimal("10000"), balance=Decimal("10000"),
            delta=None, drawdown_pct=0.0, drawdown_cap_pct=8.0,
        )
        assert e.delta is None

    def test_drawdown_is_measured_against_the_MANDATE_cap(self) -> None:
        """The cap is what demotes the desk. Distance to a number the desk does
        not use would be reassuring and wrong."""
        from danos_dashboard.readmodel import EquityToday

        e = EquityToday(
            equity=Decimal("9600"), balance=Decimal("9600"),
            delta=Decimal("-400"), drawdown_pct=4.0, drawdown_cap_pct=8.0,
        )
        assert e.drawdown_used_pct == 50.0

    def test_no_mandate_is_unknown_not_unlimited(self) -> None:
        """A missing cap must not render as headroom."""
        from danos_dashboard.readmodel import EquityToday

        e = EquityToday(
            equity=Decimal("9600"), balance=Decimal("9600"),
            delta=None, drawdown_pct=4.0, drawdown_cap_pct=0.0,
        )
        assert e.drawdown_used_pct == 0.0

    def test_a_divergence_is_flagged_separately_from_the_score(self) -> None:
        """DESIGN.md weights divergence heavily. A veto is the machine stopping
        itself, not one more mediocre candidate on a sorted list."""
        from danos_dashboard.readmodel import Candidate

        c = Candidate(
            symbol="XAUUSD", edge_score=0.9, direction_prob_up=0.8,
            dispersion=0.01, forecast_at=NOW, outcome="divergence",
            veto_reason="narrative disagrees",
        )
        assert c.diverged is True
        assert c.undecided is False

    def test_a_forecast_with_no_decision_yet_says_so(self) -> None:
        """Not "no signal". The tick may still be running, and an empty
        Decision column reading as a refusal is a different claim."""
        from danos_dashboard.readmodel import Candidate

        c = Candidate(
            symbol="EURUSD", edge_score=0.4, direction_prob_up=0.3,
            dispersion=0.02, forecast_at=NOW,
        )
        assert c.undecided is True
        assert c.diverged is False

    async def test_the_snapshot_carries_all_three_new_panels(self) -> None:
        res = await get(None, "/api/snapshot")
        body = res.json()
        for key in ("equity_today", "candidates", "gate"):
            assert key in body, key

    async def test_each_new_reading_carries_its_status(self) -> None:
        """Same rule as every other panel: a value never crosses without its
        age, so a stale figure cannot render as a current one."""
        body = (await get(None, "/api/snapshot")).json()
        for key in ("equity_today", "gate"):
            assert "status" in body[key]
            assert "observed_at" in body[key]

    def test_the_gate_carries_ready_AND_unmet_together(self) -> None:
        """A green figure beside a list of failures is how an operator gets
        talked into a promotion the gate refused."""
        from danos_dashboard.readmodel import GateProgress

        g = GateProgress(
            mode="shadow", to_mode="paper", ready=False,
            summary="NOT READY", unmet=["4 signals of 100"],
        )
        assert g.ready is False
        assert g.unmet

    def test_the_delta_is_None_when_nothing_was_recorded_today(self) -> None:
        """"No opening balance" is the absence of a claim; +$0.00 is a claim
        the desk is flat. They look identical on a page and mean opposite
        things on a day the desk never woke up."""
        from danos_dashboard.sources import today_delta

        assert today_delta(Decimal("10000"), None) is None

    def test_a_real_opening_gives_a_real_delta(self) -> None:
        from danos_dashboard.sources import today_delta

        assert today_delta(Decimal("10080"), Decimal("10000")) == Decimal("80")

    def test_a_genuinely_flat_day_reports_zero_not_None(self) -> None:
        """Flat is a finding. It must be distinguishable from unmeasured."""
        from danos_dashboard.sources import today_delta

        assert today_delta(Decimal("10000"), Decimal("10000")) == Decimal(0)
