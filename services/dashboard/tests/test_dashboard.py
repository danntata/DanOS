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
        assert len(res.json()) == 1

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
