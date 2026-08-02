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
    Candidate,
    DecisionRow,
    DeskDetail,
    DeskState,
    EquityPoint,
    EquityToday,
    FillRow,
    GateProgress,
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
                equity_today=await self._equity_today(conn),
                candidates=await self._candidates(conn),
                gate=await self._gate(conn),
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

    async def _equity_today(self, conn: Any) -> Reading[EquityToday]:
        """The headline figure and what it has done since midnight UTC.

        The drawdown CAP comes from the mandate, not from a constant here: the
        cap is what demotes the desk, and a dashboard showing distance to a
        number the desk does not use would be reassuring and wrong.
        """
        row = await conn.fetchrow(
            "SELECT ts, equity, balance, drawdown_pct FROM equity ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return Reading.missing()

        opening = await conn.fetchval(
            "SELECT balance FROM equity WHERE ts >= date_trunc('day', now() AT TIME ZONE 'UTC') "
            "ORDER BY ts LIMIT 1"
        )
        cap = await conn.fetchval(
            "SELECT (payload->>'drawdown_ceiling_pct')::float FROM mandates "
            "ORDER BY version DESC LIMIT 1"
        )
        balance = _decimal(row["balance"]) or Decimal(0)
        return Reading(
            value=EquityToday(
                equity=_decimal(row["equity"]) or Decimal(0),
                balance=balance,
                delta=today_delta(balance, _decimal(opening)),
                drawdown_pct=float(row["drawdown_pct"] or 0.0),
                # 0.0 means "no mandate recorded", which the page renders as
                # unknown rather than as an unlimited allowance.
                drawdown_cap_pct=float(cap or 0.0),
            ),
            observed_at=row["ts"],
        )

    async def _candidates(self, conn: Any) -> list[Candidate]:
        """The latest forecast per symbol, with the decision made against it.

        A LEFT JOIN on trace_id, not on symbol-and-time: the trace is the thing
        that actually ties a decision to the forecast it was made from, and
        joining on a time window would pair a decision with the wrong cycle
        whenever a tick overran.

        Ordered by edge DESC so the page does not re-sort - the ranking IS the
        panel, and two sorts is two chances to disagree.
        """
        rows = await conn.fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (payload->>'symbol')
                       payload->>'symbol' AS symbol, ts, trace_id, payload
                FROM events WHERE event = 'forecast.kronos.v1'
                ORDER BY payload->>'symbol', ts DESC
            )
            SELECT l.symbol, l.ts, l.payload AS forecast, c.payload AS consensus
            FROM latest l
            LEFT JOIN events c
              ON c.trace_id = l.trace_id AND c.event = 'consensus.score.v1'
            ORDER BY (l.payload->>'edge_score')::float DESC NULLS LAST
            """
        )
        out: list[Candidate] = []
        for row in rows:
            f = _payload(row["forecast"])
            c = _payload(row["consensus"]) if row["consensus"] is not None else {}
            out.append(
                Candidate(
                    symbol=str(row["symbol"]),
                    edge_score=float(f.get("edge_score", 0.0) or 0.0),
                    direction_prob_up=float(f.get("direction_prob_up", 0.0) or 0.0),
                    dispersion=float(f.get("dispersion", 0.0) or 0.0),
                    forecast_at=row["ts"],
                    outcome=c.get("outcome"),
                    action=c.get("action"),
                    veto_reason=c.get("veto_reason"),
                )
            )
        return out

    async def _gate(self, conn: Any) -> Reading[GateProgress]:
        """The desk's OWN assessment, rendered - never recomputed here.

        A second copy of the gate logic in the web tier would let this page
        show 'ready' on evidence the desk itself refused.
        """
        row = await conn.fetchrow(
            "SELECT ts, mode, to_mode, ready, summary, unmet, acks, killed, kill_reason "
            "FROM desk_assessment ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return Reading.missing()
        return Reading(
            value=GateProgress(
                mode=str(row["mode"]),
                to_mode=row["to_mode"],
                ready=bool(row["ready"]),
                summary=str(row["summary"]),
                unmet=list(_payload(row["unmet"]) or []),
                acknowledgements=list(_payload(row["acks"]) or []),
                killed=bool(row["killed"]),
                kill_reason=row["kill_reason"],
            ),
            observed_at=row["ts"],
        )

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


def today_delta(balance: Decimal, opening: Decimal | None) -> Decimal | None:
    """Change since the first balance recorded today, or None.

    NONE, NOT ZERO, when nothing was recorded today. A confident +$0.00 is a
    claim the desk is flat; "no opening balance" is the absence of a claim.
    Those look identical on a page and mean opposite things on a day the desk
    never woke up.

    A module function rather than an inline expression so the rule is testable
    without a database - the query around it is not, and a mutation collapsing
    None to zero survived a full suite because of that.
    """
    return None if opening is None else balance - opening


def _payload(value: Any) -> Any:
    """asyncpg hands jsonb back as a string on some driver paths and as a
    parsed object on others. Both shapes reach here."""
    if isinstance(value, str):
        import json

        return json.loads(value)
    return value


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

    async def _equity_today(self, conn: Any) -> Reading[EquityToday]:
        """The headline figure and what it has done since midnight UTC.

        The drawdown CAP comes from the mandate, not from a constant here: the
        cap is what demotes the desk, and a dashboard showing distance to a
        number the desk does not use would be reassuring and wrong.
        """
        row = await conn.fetchrow(
            "SELECT ts, equity, balance, drawdown_pct FROM equity ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return Reading.missing()

        opening = await conn.fetchval(
            "SELECT balance FROM equity WHERE ts >= date_trunc('day', now() AT TIME ZONE 'UTC') "
            "ORDER BY ts LIMIT 1"
        )
        cap = await conn.fetchval(
            "SELECT (payload->>'drawdown_ceiling_pct')::float FROM mandates "
            "ORDER BY version DESC LIMIT 1"
        )
        balance = _decimal(row["balance"]) or Decimal(0)
        return Reading(
            value=EquityToday(
                equity=_decimal(row["equity"]) or Decimal(0),
                balance=balance,
                delta=today_delta(balance, _decimal(opening)),
                drawdown_pct=float(row["drawdown_pct"] or 0.0),
                # 0.0 means "no mandate recorded", which the page renders as
                # unknown rather than as an unlimited allowance.
                drawdown_cap_pct=float(cap or 0.0),
            ),
            observed_at=row["ts"],
        )

    async def _candidates(self, conn: Any) -> list[Candidate]:
        """The latest forecast per symbol, with the decision made against it.

        A LEFT JOIN on trace_id, not on symbol-and-time: the trace is the thing
        that actually ties a decision to the forecast it was made from, and
        joining on a time window would pair a decision with the wrong cycle
        whenever a tick overran.

        Ordered by edge DESC so the page does not re-sort - the ranking IS the
        panel, and two sorts is two chances to disagree.
        """
        rows = await conn.fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (payload->>'symbol')
                       payload->>'symbol' AS symbol, ts, trace_id, payload
                FROM events WHERE event = 'forecast.kronos.v1'
                ORDER BY payload->>'symbol', ts DESC
            )
            SELECT l.symbol, l.ts, l.payload AS forecast, c.payload AS consensus
            FROM latest l
            LEFT JOIN events c
              ON c.trace_id = l.trace_id AND c.event = 'consensus.score.v1'
            ORDER BY (l.payload->>'edge_score')::float DESC NULLS LAST
            """
        )
        out: list[Candidate] = []
        for row in rows:
            f = _payload(row["forecast"])
            c = _payload(row["consensus"]) if row["consensus"] is not None else {}
            out.append(
                Candidate(
                    symbol=str(row["symbol"]),
                    edge_score=float(f.get("edge_score", 0.0) or 0.0),
                    direction_prob_up=float(f.get("direction_prob_up", 0.0) or 0.0),
                    dispersion=float(f.get("dispersion", 0.0) or 0.0),
                    forecast_at=row["ts"],
                    outcome=c.get("outcome"),
                    action=c.get("action"),
                    veto_reason=c.get("veto_reason"),
                )
            )
        return out

    async def _gate(self, conn: Any) -> Reading[GateProgress]:
        """The desk's OWN assessment, rendered - never recomputed here.

        A second copy of the gate logic in the web tier would let this page
        show 'ready' on evidence the desk itself refused.
        """
        row = await conn.fetchrow(
            "SELECT ts, mode, to_mode, ready, summary, unmet, acks, killed, kill_reason "
            "FROM desk_assessment ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return Reading.missing()
        return Reading(
            value=GateProgress(
                mode=str(row["mode"]),
                to_mode=row["to_mode"],
                ready=bool(row["ready"]),
                summary=str(row["summary"]),
                unmet=list(_payload(row["unmet"]) or []),
                acknowledgements=list(_payload(row["acks"]) or []),
                killed=bool(row["killed"]),
                kill_reason=row["kill_reason"],
            ),
            observed_at=row["ts"],
        )

    async def trace(self, trace_id: str) -> list[dict[str, Any]]:
        return self.traces.get(trace_id, [])

    async def desk_detail(self, window_hours: int) -> DeskDetail:
        return self.desk_detail_value or DeskDetail(window_hours=window_hours)
