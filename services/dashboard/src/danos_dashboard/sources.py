"""Snapshot sources: the real one over Timescale, and a fake for tests.

Every query here is a SELECT. The dashboard holds a connection with no write
grant precisely so that a bug in this file cannot become a trade.

The queries read the EVENTS table rather than any purpose-built projection.
That is deliberate: events is the permanent record and the thing every other
view is rebuilt from, so a dashboard reading it directly can never disagree
with the audit log. It costs a little query time and buys the guarantee that
what the operator sees is what actually happened.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from danos_dashboard.readmodel import (
    BudgetState,
    DecisionRow,
    DeskDetail,
    DeskState,
    EquityPoint,
    FillRow,
    Reading,
    Snapshot,
    SymbolFreshness,
)

log = logging.getLogger("danos.dashboard.sources")

RECENT_DECISIONS = 25
RECENT_REJECTIONS = 15
RECENT_FILLS = 200

# An INTERVAL literal cannot take a bind parameter, but make_interval() is an
# ordinary function and can - so the window is a real parameter rather than an
# f-string the caller influences. Clamped as well, because an unbounded window
# on a hypertable is a full history scan on every 20-second poll.
MAX_WINDOW_HOURS = 24 * 30


class TimescaleSource:
    """Reads the audit log. SELECT only."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def snapshot(self) -> Snapshot:
        now = datetime.now(UTC)
        async with self._pool.acquire() as conn:
            return Snapshot(
                generated_at=now,
                desk=await self._desk(conn),
                budget=await self._budget(conn),
                decisions=await self._decisions(conn),
                freshness=await self._freshness(conn),
                rejections=await self._rejections(conn),
                event_counts=await self._event_counts(conn),
            )

    async def _latest(self, conn: Any, event: str) -> tuple[dict[str, Any], datetime] | None:
        row = await conn.fetchrow(
            "SELECT payload, ts FROM events WHERE event = $1 ORDER BY ts DESC LIMIT 1",
            event,
        )
        if row is None:
            return None
        payload = row["payload"]
        if isinstance(payload, str):
            import json

            payload = json.loads(payload)
        return payload, row["ts"]

    async def _desk(self, conn: Any) -> Reading[DeskState]:
        found = await self._latest(conn, "desk.state.v1")
        if found is None:
            return Reading.missing()
        payload, ts = found
        return Reading(
            value=DeskState(
                mode=str(payload.get("mode", "unknown")),
                equity=_decimal(payload.get("equity")),
                peak_equity=_decimal(payload.get("peak_equity")),
                open_positions=int(payload.get("open_positions", 0) or 0),
                demotion_reason=payload.get("demotion_reason"),
            ),
            observed_at=ts,
        )

    async def _budget(self, conn: Any) -> Reading[BudgetState]:
        found = await self._latest(conn, "governor.budget.v1")
        if found is None:
            return Reading.missing()
        payload, ts = found
        return Reading(
            value=BudgetState(
                spent_usd=_decimal(payload.get("spent_today_usd")) or Decimal(0),
                hard_cap_usd=_decimal(payload.get("hard_cap_usd")) or Decimal(0),
                debates=int(payload.get("debates_today", 0) or 0),
                denials=int(payload.get("debates_denied_today", 0) or 0),
                exhausted=bool(payload.get("exhausted", False)),
                drift_pct=payload.get("estimate_vs_actual_drift_pct"),
            ),
            observed_at=ts,
        )

    async def _decisions(self, conn: Any) -> list[DecisionRow]:
        rows = await conn.fetch(
            "SELECT payload, ts, trace_id FROM events "
            "WHERE event = 'consensus.score.v1' ORDER BY ts DESC LIMIT $1",
            RECENT_DECISIONS,
        )
        out: list[DecisionRow] = []
        for row in rows:
            p = row["payload"]
            if isinstance(p, str):
                import json

                p = json.loads(p)
            out.append(
                DecisionRow(
                    ts=row["ts"],
                    symbol=str(p.get("symbol", "?")),
                    outcome=str(p.get("outcome", "unknown")),
                    action=p.get("action"),
                    confidence=float(p.get("confidence", 0.0) or 0.0),
                    size_multiplier=float(p.get("size_multiplier", 0.0) or 0.0),
                    veto_reason=p.get("veto_reason"),
                    trace_id=row["trace_id"],
                )
            )
        return out

    async def _freshness(self, conn: Any) -> list[SymbolFreshness]:
        """Per symbol: when it last forecast, and whether it is failing now.

        A LEFT JOIN rather than two round trips, because a symbol that has
        NEVER forecast must still appear - it is the most important row on the
        panel and an inner join would hide it.
        """
        rows = await conn.fetch(
            """
            WITH last_good AS (
                SELECT payload->>'symbol' AS symbol, MAX(ts) AS ts
                FROM events WHERE event = 'forecast.kronos.v1'
                GROUP BY 1
            ),
            last_stale AS (
                SELECT DISTINCT ON (payload->>'symbol')
                       payload->>'symbol' AS symbol,
                       (payload->>'consecutive_failures')::int AS failures,
                       payload->>'reason' AS reason,
                       ts
                FROM events WHERE event = 'market.stale.v1'
                ORDER BY payload->>'symbol', ts DESC
            )
            SELECT COALESCE(g.symbol, s.symbol) AS symbol,
                   g.ts AS last_forecast_at,
                   COALESCE(s.failures, 0) AS failures,
                   s.reason AS reason,
                   s.ts AS stale_at
            FROM last_good g
            FULL OUTER JOIN last_stale s ON g.symbol = s.symbol
            ORDER BY 1
            """
        )
        out: list[SymbolFreshness] = []
        for row in rows:
            # A stale report older than the last good forecast is history, not
            # a current fault. Reporting it would leave a red row on a symbol
            # that recovered.
            failures = int(row["failures"] or 0)
            good_at, stale_at = row["last_forecast_at"], row["stale_at"]
            if good_at is not None and stale_at is not None and good_at >= stale_at:
                failures, reason = 0, None
            else:
                reason = row["reason"]

            out.append(
                SymbolFreshness(
                    symbol=str(row["symbol"]),
                    last_forecast_at=good_at,
                    consecutive_failures=failures,
                    reason=reason,
                )
            )
        return out

    async def _rejections(self, conn: Any) -> list[dict[str, Any]]:
        rows = await conn.fetch(
            "SELECT payload, ts, trace_id FROM events "
            "WHERE event = 'order.rejected.v1' ORDER BY ts DESC LIMIT $1",
            RECENT_REJECTIONS,
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            p = row["payload"]
            if isinstance(p, str):
                import json

                p = json.loads(p)
            out.append(
                {
                    "ts": row["ts"].isoformat(),
                    "symbol": p.get("symbol"),
                    "reason": p.get("reason"),
                    "detail": p.get("detail"),
                    "trace_id": row["trace_id"],
                }
            )
        return out

    async def _event_counts(self, conn: Any) -> dict[str, int]:
        rows = await conn.fetch(
            "SELECT event, COUNT(*) AS n FROM events "
            "WHERE ts > now() - INTERVAL '24 hours' GROUP BY 1 ORDER BY 2 DESC"
        )
        return {str(r["event"]): int(r["n"]) for r in rows}

    async def trace(self, trace_id: str) -> list[dict[str, Any]]:
        """The forensic view: every event sharing one trace id, in order.

        This is the query events_trace_idx exists for, and the reason the whole
        envelope carries a trace id at all.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ts, event, producer, payload FROM events WHERE trace_id = $1 ORDER BY ts",
                trace_id,
            )
        out: list[dict[str, Any]] = []
        for row in rows:
            p = row["payload"]
            if isinstance(p, str):
                import json

                p = json.loads(p)
            out.append(
                {
                    "ts": row["ts"].isoformat(),
                    "event": row["event"],
                    "producer": row["producer"],
                    "payload": p,
                }
            )
        return out


    async def desk_detail(self, window_hours: int) -> DeskDetail:
        """The desk view over a bounded window.

        `equity` and `fills` are real tables, not the events log - they are
        what the broker reported, written by the reconciler. The rest of this
        file reads events on purpose; here the broker's own numbers ARE the
        record, and deriving them from events would put a second opinion on
        the screen next to the account statement.
        """
        window = max(1, min(window_hours, MAX_WINDOW_HOURS))
        async with self._pool.acquire() as conn:
            equity_rows = await conn.fetch(
                "SELECT ts, equity, balance, drawdown_pct FROM equity "
                "WHERE ts > now() - make_interval(hours => $1) ORDER BY ts",
                window,
            )
            fill_rows = await conn.fetch(
                "SELECT ts, symbol, side, volume, fill_price, expected_price, "
                "slippage_bps, fee, mode, trace_id FROM fills "
                "WHERE ts > now() - make_interval(hours => $1) "
                "ORDER BY ts DESC LIMIT $2",
                window,
                RECENT_FILLS,
            )
            desk = await self._desk(conn)

        return DeskDetail(
            window_hours=window,
            equity_curve=[
                EquityPoint(
                    ts=r["ts"],
                    equity=_decimal(r["equity"]) or Decimal(0),
                    balance=_decimal(r["balance"]) or Decimal(0),
                    drawdown_pct=float(r["drawdown_pct"] or 0.0),
                )
                for r in equity_rows
            ],
            # Newest first, and left that way: a blotter is read top-down for
            # "what just happened", not chronologically from the window's edge.
            fills=[
                FillRow(
                    ts=r["ts"],
                    symbol=str(r["symbol"]),
                    side=str(r["side"]),
                    volume=_decimal(r["volume"]) or Decimal(0),
                    fill_price=_decimal(r["fill_price"]) or Decimal(0),
                    expected_price=_decimal(r["expected_price"]) or Decimal(0),
                    slippage_bps=float(r["slippage_bps"] or 0.0),
                    fee=_decimal(r["fee"]) or Decimal(0),
                    mode=str(r["mode"]),
                    trace_id=str(r["trace_id"]),
                )
                for r in fill_rows
            ],
            # Carried as a Reading, not an int: "0 open positions" and "the
            # desk has not reported in an hour" look identical as a number
            # and mean opposite things.
            open_positions=Reading(
                value=desk.value.open_positions if desk.value else None,
                observed_at=desk.observed_at,
            ),
        )


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ValueError, ArithmeticError):
        return None


class FakeSource:
    """An in-memory source. Defaults to the EMPTY system, because that is the
    state the dashboard most often gets wrong."""

    def __init__(self, snapshot: Snapshot | None = None) -> None:
        self.snapshot_value = snapshot or Snapshot(
            generated_at=datetime.now(UTC),
            desk=Reading.missing(),
            budget=Reading.missing(),
        )
        self.traces: dict[str, list[dict[str, Any]]] = {}
        self.desk_detail_value: DeskDetail | None = None

    async def snapshot(self) -> Snapshot:
        return self.snapshot_value

    async def trace(self, trace_id: str) -> list[dict[str, Any]]:
        return self.traces.get(trace_id, [])

    async def desk_detail(self, window_hours: int) -> DeskDetail:
        return self.desk_detail_value or DeskDetail(window_hours=window_hours)
