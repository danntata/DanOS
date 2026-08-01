"""Mission Control: the HTTP surface.

READ-ONLY. There is no POST, PUT, PATCH or DELETE in this file, and a test
asserts that by walking the route table. A dashboard that can also steer is a
second control plane with none of the desk's safety ordering behind it - no
mandate check, no reconciliation gate, no mode WAL. The one pane that shows you
everything must not also be the one pane that can do anything.

The page is a single self-contained document with no build step and no CDN:
that keeps the image small, works on a box with no npm, and means the dashboard
cannot break because a third party changed a URL.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from danos_webauth import build_auth
from danos_webauth.middleware import install_auth
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from danos_dashboard.desk_page import render_desk_page
from danos_dashboard.page import render_page
from danos_dashboard.readmodel import DashboardSource, DeskDetail, Snapshot
from danos_dashboard.sources import FakeSource, TimescaleSource

log = logging.getLogger("danos.dashboard")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        # str, not float: a budget rendered through binary floating point is a
        # budget that disagrees with the ledger.
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


def snapshot_to_json(snapshot: Snapshot, now: datetime | None = None) -> dict[str, Any]:
    """Serialise a Snapshot WITH its statuses.

    The status is computed here rather than in the browser so that a stale
    reading is stale by the time it reaches the page. Client-side clocks are
    wrong often enough that 'is this fresh?' must not depend on one.
    """
    ts = now or datetime.now(UTC)

    def reading(r: Any) -> dict[str, Any]:
        age = r.age(ts)
        return {
            "status": r.status(ts),
            "observed_at": r.observed_at.isoformat() if r.observed_at else None,
            "age_seconds": age.total_seconds() if age else None,
            "value": _jsonable(asdict(r.value)) if r.value is not None else None,
        }

    return {
        "generated_at": snapshot.generated_at.isoformat(),
        "any_data": snapshot.any_data,
        "worst_status": snapshot.worst_status(ts),
        "desk": reading(snapshot.desk),
        "budget": reading(snapshot.budget),
        "decisions": [_jsonable(asdict(d)) for d in snapshot.decisions],
        "freshness": [_jsonable(asdict(f)) for f in snapshot.freshness],
        "rejections": _jsonable(snapshot.rejections),
        "event_counts": snapshot.event_counts,
    }


def desk_to_json(detail: DeskDetail, now: datetime | None = None) -> dict[str, Any]:
    """Serialise a DeskDetail WITH the derived figures already computed.

    The derivations live in the read model, not the browser, so the page can
    never disagree with the API about what the P&L was - and so `pnl: null`
    stays null all the way to the screen instead of becoming a JavaScript 0.
    """
    ts = now or datetime.now(UTC)
    pos = detail.open_positions
    return {
        "window_hours": detail.window_hours,
        "any_data": detail.any_data,
        "pnl": _jsonable(detail.pnl),
        "max_drawdown_pct": detail.max_drawdown_pct,
        "fees": _jsonable(detail.fees),
        "slippage_bias_bps": detail.slippage_bias_bps,
        "worst_slippage_bps": detail.worst_slippage_bps,
        "equity_points": len(detail.equity_curve),
        "equity_curve": [_jsonable(asdict(p)) for p in detail.equity_curve],
        "fills": [_jsonable(asdict(f)) for f in detail.fills],
        "open_positions": {
            "value": pos.value,
            "status": pos.status(ts),
            "observed_at": pos.observed_at.isoformat() if pos.observed_at else None,
        },
    }


def create_app(source: DashboardSource | None = None) -> FastAPI:
    resolved: dict[str, DashboardSource | None] = {"source": source}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved["source"] is None:
            dsn = os.environ.get("DANOS_DASHBOARD_DSN", "")
            if dsn:
                import asyncpg

                # A read-only pool. The grant is enforced in the database too;
                # this is the second lock, not the only one.
                pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
                resolved["source"] = TimescaleSource(pool)
                log.info("dashboard connected to the audit log")
            else:
                # NOT a silent fallback to fake data. An empty source renders
                # as "no data", which is the truth, rather than as a healthy
                # system built from nothing.
                log.warning("DANOS_DASHBOARD_DSN unset; serving the EMPTY state")
                resolved["source"] = FakeSource()
        yield

    app = FastAPI(
        title="DanOS Mission Control",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
    )

    def _source() -> DashboardSource:
        src = resolved["source"]
        if src is None:
            raise HTTPException(status_code=503, detail="dashboard source not ready")
        return src

    # Read-only does not mean public: this pane shows positions, equity and
    # every decision the desk has made.
    install_auth(app, build_auth(), surface="Mission Control")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse(render_page())

    @app.get("/api/snapshot")
    async def api_snapshot() -> JSONResponse:
        snap = await _source().snapshot()
        return JSONResponse(snapshot_to_json(snap))

    @app.get("/desk", response_class=HTMLResponse)
    async def desk() -> HTMLResponse:
        return HTMLResponse(render_desk_page())

    @app.get("/api/desk")
    async def api_desk(hours: int = Query(default=24, ge=1, le=24 * 30)) -> JSONResponse:
        # Bounded by FastAPI rather than by the source: an unbounded window on
        # a hypertable is a scan of the entire history on every poll.
        detail = await _source().desk_detail(hours)
        return JSONResponse(desk_to_json(detail))

    @app.get("/api/trace/{trace_id}")
    async def api_trace(trace_id: str) -> JSONResponse:
        events = await _source().trace(trace_id)
        if not events:
            raise HTTPException(status_code=404, detail=f"no events for trace {trace_id}")
        return JSONResponse(_jsonable(events))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """Reports whether the dashboard can READ, and says so plainly.

        `ok` here means "this service is up", never "the trading system is
        healthy" - conflating those is how a dead desk gets a green tick.
        """
        try:
            snap = await _source().snapshot()
        except Exception as exc:  # noqa: BLE001 - health checks never raise
            log.exception("dashboard health check failed")
            return {"status": "degraded", "detail": f"{type(exc).__name__}"}
        return {
            "status": "ok",
            "detail": "dashboard is serving; see system_status for the DESK",
            "system_status": snap.worst_status(),
            "has_data": snap.any_data,
        }

    return app


app = create_app()
