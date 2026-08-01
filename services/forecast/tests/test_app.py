"""The forecast HTTP surface, and the readiness contract in particular.

THIS FILE EXISTS BECAUSE OF A DEADLOCK THAT A FULLY GREEN SUITE ALLOWED.

`/ready` reported 200 only once the model was loaded, and the model was loaded
only by serving a forecast request - but compose will not route a request to a
container until `/ready` answers 200. The container could therefore never
become ready, `docker compose up` failed with "dependency failed to start", and
nothing in the test suite touched the HTTP surface at all.

The comment on the loader said "once, at startup". Nothing called it at
startup. So the tests here are about the START, not the happy path.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from danos_data.ports import FakeBus, FakeStore
from danos_forecast.app import create_app
from danos_forecast.kronos import FakeForecaster
from danos_forecast.service import ForecastService


class SlowForecaster(FakeForecaster):
    """A forecaster whose load takes a moment and can be made to fail."""

    def __init__(self, *, delay: float = 0.0, fail: bool = False) -> None:
        super().__init__()
        self.is_ready = False
        self.delay = delay
        self.fail = fail
        self.warm_calls = 0

    async def warm(self) -> None:
        self.warm_calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            msg = "model id does not resolve"
            raise RuntimeError(msg)
        self.is_ready = True


def service_with(forecaster: Any) -> ForecastService:
    # The SHARED fakes, not locally-written stand-ins. A hand-rolled stub that
    # does not actually satisfy the Protocol is a test passing against a shape
    # production never sees.
    return ForecastService(forecaster=forecaster, store=FakeStore(), bus=FakeBus())


async def running(app: Any) -> Any:
    """httpx's ASGITransport does NOT run lifespan, so a plain client would
    test an app whose startup never happened - which is precisely the code
    under test here."""
    return app.router.lifespan_context(app)


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://forecast"
    )


class TestReadinessIsReachableWithoutTraffic:
    async def test_startup_warms_the_model_with_no_request_at_all(self) -> None:
        """THE DEADLOCK. Readiness must be reachable from startup alone.

        If the only way to load the model is to serve a forecast, and the only
        way to receive a forecast is to already be ready, the container never
        starts. No amount of waiting fixes it.
        """
        forecaster = SlowForecaster()
        app = create_app(service_with(forecaster))

        async with await running(app):
            for _ in range(50):
                if forecaster.warm_calls:
                    break
                await asyncio.sleep(0.01)
            async with client(app) as c:
                for _ in range(50):
                    if (await c.get("/ready")).status_code == 200:
                        break
                    await asyncio.sleep(0.01)
                assert (await c.get("/ready")).status_code == 200

        assert forecaster.warm_calls == 1

    async def test_health_answers_while_the_model_is_still_loading(self) -> None:
        """Warming must not block the event loop. A container that stops
        answering /health during a multi-minute download looks dead, and
        whatever is watching it will restart it - forever."""
        forecaster = SlowForecaster(delay=5.0)
        app = create_app(service_with(forecaster))

        async with await running(app), client(app) as c:
            health = await asyncio.wait_for(c.get("/health"), timeout=1.0)
            ready = await c.get("/ready")

        assert health.status_code == 200
        assert ready.status_code == 503

    async def test_ready_and_health_are_different_questions(self) -> None:
        forecaster = SlowForecaster(delay=5.0)
        app = create_app(service_with(forecaster))

        async with await running(app), client(app) as c:
            assert (await c.get("/health")).json()["status"] == "ok"
            assert (await c.get("/ready")).status_code == 503


class TestAFailedLoadIsVisible:
    async def test_a_load_failure_leaves_ready_503_and_does_not_crash(self) -> None:
        """The container keeps answering /health, so a silent failure shows up
        only as a /ready that never flips - with no stated reason. That is how
        a wrong model id costs an afternoon."""
        forecaster = SlowForecaster(fail=True)
        app = create_app(service_with(forecaster))

        async with await running(app):
            for _ in range(50):
                if forecaster.warm_calls:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            async with client(app) as c:
                assert (await c.get("/ready")).status_code == 503
                assert (await c.get("/health")).status_code == 200

    async def test_the_failure_is_logged_loudly(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        forecaster = SlowForecaster(fail=True)
        app = create_app(service_with(forecaster))

        with caplog.at_level("ERROR"):
            async with await running(app):
                for _ in range(50):
                    if forecaster.warm_calls:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)

        assert any("FAILED TO LOAD" in r.message for r in caplog.records)


class TestWarmIsOnTheProtocolNotJustKronos:
    async def test_the_stub_can_be_warmed_too(self) -> None:
        """The composition root must not have to ask which forecaster it is
        holding. A `warm` that only exists on the real adapter puts an
        isinstance check in the startup path."""
        stub = FakeForecaster()
        await stub.warm()
        assert await stub.ready() is True
