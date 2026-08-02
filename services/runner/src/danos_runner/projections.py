"""Projection tables: the ones with readers that had no writer.

`token_spend` and `debates` were both created in migration 001, both read - by
the Fincept views, by the MCP surfaces, by the promotion gate - and both
written by nothing. Everything landed in `events` only.

They are dual-written here rather than derived by a projector, deliberately:
a projector is a second process that can fall behind or die, and "the debate
transcript is missing" would then be indistinguishable from "the projector is
down". Written inline, a missing row means the debate did not happen.

BOTH WRITES FAIL SOFT. Bookkeeping must never turn a completed debate into an
exception on the trading path - but both log loudly, because an unrecorded
debate is one the trace screen cannot explain.
"""

_SPEND_DOC = """The durable half of the token budget.

`token_spend` existed in migration 001 from the beginning, was read by the
Fincept views and by mcp-governor, and was written by NOTHING. The governor
kept its ledger in memory and the runner constructed a fresh governor on every
start, so the daily cap reset to zero on every restart - and a crash-looping
process therefore got a full budget on each attempt.

That is the financial circuit breaker defeated by a restart loop, and this
codebase watched the runner restart-loop twice in one afternoon.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from decimal import Decimal
from typing import Any

log = logging.getLogger("danos.runner.projections")


class PostgresSpendStore:
    """Reads and writes `token_spend`. One row per settled debate."""

    def __init__(self, pool: Any, *, service: str = "council") -> None:
        self._pool = pool
        self._service = service

    async def today_total(self, day: date) -> tuple[Decimal, int]:
        """What has already been spent on `day`, in UTC.

        COALESCE to zero for the sum but the count is separate: a day with no
        debates and a day whose rows failed to load must not both report a
        zero the cap then treats as a fresh budget. A read failure raises
        rather than returning zero - see the caller.
        """
        row = await self._pool.fetchrow(
            "SELECT COALESCE(sum(COALESCE(usd_actual, usd_est)), 0) AS spent, "
            "       count(*) AS debates "
            "FROM token_spend "
            "WHERE ts >= $1::date AND ts < ($1::date + INTERVAL '1 day')",
            day,
        )
        return Decimal(str(row["spent"])), int(row["debates"])

    async def record(
        self,
        *,
        trace_id: str,
        model: str,
        tokens_in: int,
        tokens_out: int,
        usd_est: Decimal,
        usd_actual: Decimal | None,
    ) -> None:
        await self._pool.execute(
            "INSERT INTO token_spend "
            "(ts, trace_id, service, model, tokens_in, tokens_out, usd_est, usd_actual) "
            "VALUES (now(), $1, $2, $3, $4, $5, $6, $7)",
            trace_id,
            self._service,
            model,
            tokens_in,
            tokens_out,
            usd_est,
            usd_actual,
        )


class PostgresDebateStore:
    """Writes `debates`. One row per verdict, keyed by the decision's trace."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def record(
        self,
        *,
        trace_id: str,
        symbol: str,
        transcript: dict[str, Any],
        verdict: str | None,
        confidence: float | None,
        cost_usd: Decimal,
    ) -> None:
        """ON CONFLICT DO NOTHING, because trace_id is the primary key.

        A retried tick must not raise on a debate it already recorded - and it
        must not overwrite one either: the first verdict for a trace is the one
        the desk actually acted on, and replacing it would rewrite history to
        match a decision that was never taken.
        """
        await self._pool.execute(
            "INSERT INTO debates (trace_id, ts, symbol, transcript, verdict, confidence, cost_usd) "
            "VALUES ($1, now(), $2, $3::jsonb, $4, $5, $6) "
            "ON CONFLICT (trace_id) DO NOTHING",
            trace_id,
            symbol,
            json.dumps(transcript),
            verdict,
            confidence,
            cost_usd,
        )
