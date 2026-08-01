"""The forecast service's HTTP surface.

WHY THIS SERVICE IS SEPARATE AT ALL: torch. The CPU-only wheel is ~200MB and
the model is another few hundred; the runner that owns the tick is a handful of
megabytes. Putting them in one image would make every deploy of the desk carry
a machine-learning stack it never calls, on a box chosen for being cheap.

    runner ──HTTP──► forecast (torch lives HERE, and only here)

THE REQUEST CARRIES A snapshot_id, NOT BARS. 500 candles per symbol per cycle
would be a megabyte of JSON on every tick, and it would let the caller decide
which bars were forecast - so two services could disagree about what "the
window" meant. The forecast service reads the window from Timescale itself, by
id. Pointers, not cargo, all the way down.

READINESS IS NOT LIVENESS. /health says the process is answering. /ready says
the MODEL is loaded and a forecast would actually succeed. Compose waits on the
second, because a container that accepts requests it cannot serve just moves
the failure to the caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from danos_forecast.forecaster import Forecaster
from danos_forecast.service import ForecastService, ForecastSpec

log = logging.getLogger("danos.forecast.app")


class ForecastRequest(BaseModel):
    """A pointer plus the sampling dials. Never the bars themselves."""

    snapshot_id: str
    symbol: str
    timeframe: str = "5m"
    # Optional so a manual curl still works, but the runner ALWAYS sends it.
    # Absent means "nobody upstream had one", not "start a new chain here".
    trace_id: str | None = None
    horizon_bars: int = Field(default=12, gt=0)
    sample_count: int = Field(
        default=30,
        ge=2,
        description="At least 2: one path is a point estimate, not a distribution",
    )


def create_app(service: ForecastService | None = None) -> FastAPI:
    resolved: dict[str, ForecastService | None] = {"service": service}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved["service"] is None:
            resolved["service"] = await _build_from_env()

        # WARM IN THE BACKGROUND, and let /health answer while it happens.
        #
        # Not inline: the load is a multi-minute download on a cold volume and
        # blocking startup here would make the container look dead rather than
        # warming. Not lazy either - that was the deadlock. /ready stays 503
        # until this finishes, which is exactly what /ready is for.
        svc = resolved["service"]
        assert svc is not None
        warming = asyncio.create_task(_warm(svc), name="warm-forecaster")
        try:
            yield
        finally:
            warming.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await warming

    app = FastAPI(title="DanOS forecast", version="0.1.0", lifespan=lifespan)

    def _svc() -> ForecastService:
        svc = resolved["service"]
        if svc is None:
            raise HTTPException(status_code=503, detail="forecast service not wired")
        return svc

    @app.post("/forecast")
    async def forecast(req: ForecastRequest) -> dict[str, Any]:
        """Forecast one snapshot.

        A 422 rather than a null body when the forecast could not be produced:
        the caller must not be able to mistake "no forecast" for "a forecast
        that happens to be empty". The service has already published the
        staleness event by the time this returns.
        """
        spec = ForecastSpec(
            symbol=req.symbol,
            snapshot_id=req.snapshot_id,
            timeframe=req.timeframe,
            horizon_bars=req.horizon_bars,
            sample_count=req.sample_count,
            trace_id=req.trace_id,
        )
        event = await _svc().forecast_one(spec)
        if event is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{req.symbol}: no forecast produced for snapshot "
                    f"{req.snapshot_id}; staleness has been published"
                ),
            )
        return event.model_dump(mode="json")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "detail": "process is answering; see /ready for the model"}

    @app.get("/ready")
    async def ready() -> dict[str, Any]:
        """Is the MODEL loaded? Distinct from /health on purpose.

        A container that accepts forecast requests it cannot serve just relocates
        the failure to the runner, one tick later, with less context.
        """
        svc = resolved["service"]
        if svc is None:
            raise HTTPException(status_code=503, detail="service not wired")
        loaded = await svc.forecaster_ready()
        if not loaded:
            raise HTTPException(status_code=503, detail="model not loaded yet")
        return {"status": "ready"}

    return app


async def _warm(service: ForecastService) -> None:
    """Load the model, and SAY SO EITHER WAY.

    A failure here must be loud. The container keeps answering /health, so
    without this log the only symptom is a /ready that stays 503 forever with
    no stated reason - which is how a wrong model id turns into an afternoon.
    """
    try:
        log.info("warming the forecaster; /ready stays 503 until this finishes")
        await service.warm()
    except Exception:
        log.exception("FORECASTER FAILED TO LOAD - /ready will stay 503")
        return
    log.info("forecaster loaded; /ready will now answer 200")


async def _build_from_env() -> ForecastService:
    """Wire the real service. Imports the heavy adapters HERE, not at module
    scope, so this module stays importable in a test process with no ML stack."""
    from danos_data.bus import AuditedBus, RedisBus
    from danos_data.store import TimescaleStore

    from danos_forecast.kronos import FakeForecaster, KronosForecaster

    dsn = os.environ["DANOS_DB_URL"]
    redis_url = os.environ.get("DANOS_REDIS_URL", "redis://redis:6379/0")

    store = TimescaleStore(dsn)
    await store.connect()
    bus = RedisBus(redis_url)
    await bus.connect()

    # Same rule as the benchmark entrypoint: the stub is opt-in and loud, never
    # a fallback. Silently benchmarking or serving a stub would report excellent
    # numbers for a model that is not there.
    forecaster: Forecaster
    if os.environ.get("DANOS_USE_FAKE_FORECASTER") == "1":
        log.warning("DANOS_USE_FAKE_FORECASTER=1 - serving the STUB, not Kronos")
        forecaster = FakeForecaster()
    else:
        forecaster = KronosForecaster(
            model_id=os.environ.get("DANOS_KRONOS_MODEL", "NeoQuasar/Kronos-mini"),
            device=os.environ.get("DANOS_KRONOS_DEVICE", "cpu"),
        )

    return ForecastService(forecaster=forecaster, store=store, bus=AuditedBus(bus, store))


app = create_app()
