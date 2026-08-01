"""The durable half of the token budget.

`token_spend` existed in migration 001 from the beginning, was read by the
Fincept views and by mcp-governor, and was written by NOTHING. The governor
kept its ledger in memory and the runner constructed a fresh governor on every
start, so the daily cap reset to zero on every restart - and a crash-looping
process therefore got a full budget on each attempt.

That is the financial circuit breaker defeated by a restart loop, and this
codebase watched the runner restart-loop twice in one afternoon.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any

log = logging.getLogger("danos.runner.spend")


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
