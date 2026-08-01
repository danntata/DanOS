"""The admin surface.

The page can ask for anything. Almost every test here is about the gap between
asking and it happening - because the whole safety argument rests on this tier
having no authority of its own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from danos_config.app import create_app
from danos_contracts.control import ControlCommand
from danos_desk.promotion import CROSSING_INTO_REAL_MONEY

from conftest import TEST_PASSWORD


@dataclass
class FakeQueue:
    """Records what was filed. Applies nothing - which is the point."""

    filed: list[ControlCommand] = field(default_factory=list)
    assessment_value: dict[str, Any] | None = None
    recent_value: list[dict[str, Any]] = field(default_factory=list)

    async def enqueue(self, command: ControlCommand) -> int:
        self.filed.append(command)
        return len(self.filed)

    async def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.recent_value

    async def assessment(self) -> dict[str, Any] | None:
        return self.assessment_value


READY_DEMO = {
    "ts": "2026-08-01T12:00:00+00:00",
    "mode": "demo",
    "to_mode": "micro_live",
    "ready": True,
    "summary": "Ready for REVIEW: demo -> micro_live.",
    "unmet": [],
    "acks": [CROSSING_INTO_REAL_MONEY],
    "evidence": {"trades": 120},
    "killed": False,
    "kill_reason": None,
}


@pytest.fixture
async def queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
async def client(queue: FakeQueue, tmp_path: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(store_dir=tmp_path, control=queue)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ui"
    ) as c:
        await c.post("/login", data={"password": TEST_PASSWORD})
        yield c


class TestTheGate:
    async def test_the_admin_page_needs_a_session(self, tmp_path: Any) -> None:
        app = create_app(store_dir=tmp_path, control=FakeQueue())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ui"
        ) as anon:
            assert (await anon.get("/admin")).status_code == 401

    async def test_filing_a_command_needs_a_session(self, tmp_path: Any) -> None:
        """The unauthenticated kill switch would be a denial-of-service button
        for anything that can route to the container."""
        q = FakeQueue()
        app = create_app(store_dir=tmp_path, control=q)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ui"
        ) as anon:
            resp = await anon.post(
                "/api/control",
                json={"action": "kill", "requested_by": "x", "reason": "y"},
            )
        assert resp.status_code == 401
        assert q.filed == []


class TestFilingIsNotApplying:
    async def test_a_filed_command_returns_202_not_200(
        self, client: httpx.AsyncClient
    ) -> None:
        """202 ACCEPTED. The desk has not seen it yet, so a 200 would be the
        web tier reporting an outcome it does not know."""
        resp = await client.post(
            "/api/control",
            json={"action": "kill", "requested_by": "dan", "reason": "spread blew out"},
        )
        assert resp.status_code == 202
        assert resp.json()["status"] == "pending"

    async def test_the_command_reaches_the_queue_verbatim(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        await client.post(
            "/api/control",
            json={"action": "kill", "requested_by": "dan", "reason": "spread blew out"},
        )
        filed = queue.filed[0]
        assert filed.requested_by == "dan"
        assert filed.reason == "spread blew out"


class TestTheLogNeedsAName:
    async def test_an_unnamed_requester_is_refused(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        """No default. 'operator' would make the command log unable to answer
        the only question it exists to answer."""
        resp = await client.post(
            "/api/control", json={"action": "kill", "requested_by": "", "reason": "x"}
        )
        assert resp.status_code == 422
        assert queue.filed == []

    async def test_a_reasonless_command_is_refused(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        resp = await client.post(
            "/api/control", json={"action": "kill", "requested_by": "dan", "reason": ""}
        )
        assert resp.status_code == 422
        assert queue.filed == []

    async def test_a_promotion_without_a_target_is_refused(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        """Without a target, 'promote' means one step up from wherever the desk
        happens to be when it is applied."""
        resp = await client.post(
            "/api/control",
            json={"action": "promote", "requested_by": "dan", "reason": "ready"},
        )
        assert resp.status_code == 422
        assert queue.filed == []


class TestAcknowledgementsComeFromTheHuman:
    async def test_the_ticked_boxes_travel_with_the_command(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        await client.post(
            "/api/control",
            json={
                "action": "promote",
                "requested_by": "dan",
                "reason": "ten clean days",
                "target_mode": "micro_live",
                "acknowledged": [CROSSING_INTO_REAL_MONEY],
            },
        )
        assert queue.filed[0].acknowledged == (CROSSING_INTO_REAL_MONEY,)

    async def test_an_unticked_promotion_is_filed_and_the_DESK_refuses_it(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        """The web tier does NOT enforce the acknowledgement. It files what the
        operator sent and the desk refuses it - so a modified page, a curl, or
        a stale tab all hit the same gate rather than the browser's opinion of
        it. The button is a convenience; the gate is in the runner."""
        resp = await client.post(
            "/api/control",
            json={
                "action": "promote",
                "requested_by": "dan",
                "reason": "ready",
                "target_mode": "micro_live",
            },
        )
        assert resp.status_code == 202
        assert queue.filed[0].acknowledged == ()


class TestNoChannelIsNotSilence:
    async def test_a_missing_channel_is_a_503_not_a_shrug(self, tmp_path: Any) -> None:
        """An admin page whose buttons silently go nowhere is worse than one
        that says it cannot reach the desk."""
        app = create_app(store_dir=tmp_path, control=None)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ui"
        ) as c:
            await c.post("/login", data={"password": TEST_PASSWORD})
            resp = await c.post(
                "/api/control",
                json={"action": "kill", "requested_by": "dan", "reason": "x"},
            )
        assert resp.status_code == 503
        assert "Nothing was filed" in resp.json()["detail"]


class TestTheAssessmentIsRenderedNotComputed:
    async def test_the_page_serves_what_the_desk_published(
        self, client: httpx.AsyncClient, queue: FakeQueue
    ) -> None:
        queue.assessment_value = READY_DEMO
        body = (await client.get("/api/control")).json()
        assert body["assessment"]["summary"] == READY_DEMO["summary"]
        assert body["assessment"]["acks"] == [CROSSING_INTO_REAL_MONEY]

    async def test_no_assessment_is_null_not_a_default(
        self, client: httpx.AsyncClient
    ) -> None:
        """A desk that has never published and one that published bad news are
        different situations. Rendering 'shadow, not ready' for both describes
        a system nobody has heard from in the words used for one they have."""
        body = (await client.get("/api/control")).json()
        assert body["assessment"] is None

    async def test_the_page_has_no_promotion_criteria_of_its_own(self) -> None:
        """If the web tier held a second copy of the gate, an operator could
        authorise against one reading of the evidence and have it applied
        against another."""
        from danos_config import admin_page

        source = admin_page.render_admin_page()
        for leaked in ("required_clean_days", "min_trades", "max_drawdown_pct"):
            assert leaked not in source


class TestReachability:
    async def test_the_admin_page_renders(self, client: httpx.AsyncClient) -> None:
        resp = await client.get("/admin", headers={"Accept": "text/html"})
        assert resp.status_code == 200
        assert "Kill switch" in resp.text

    async def test_it_is_reachable_from_the_vault(self, client: httpx.AsyncClient) -> None:
        resp = await client.get("/", headers={"Accept": "text/html"})
        assert 'href="/admin"' in resp.text

    async def test_the_vault_still_reveals_no_secret(self, tmp_path: Any) -> None:
        """The new routes must not have widened the one rule the vault has."""
        app = create_app(store_dir=tmp_path, control=FakeQueue())
        for route in app.routes:
            path = getattr(route, "path", "")
            assert "reveal" not in path
            assert not path.endswith("/value")
