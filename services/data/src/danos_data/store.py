"""TimescaleStore: the real SnapshotStore, over asyncpg.

    write_candles()  ──► candles hypertable, tagged with a fresh snapshot_id
    write_event()    ──► events hypertable, the append-only audit log

IDEMPOTENCY MATTERS HERE. The primary key is (symbol, timeframe, venue, ts), and
a fetch window overlaps the previous one by design - 500 bars every 15 minutes
re-delivers ~495 bars you already have. So the insert is ON CONFLICT DO UPDATE
rather than DO NOTHING: a bar's final values can legitimately change while its
candle is still forming, and the freshest read wins.

That also makes a retry safe. A cycle that half-wrote and crashed can simply run
again.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

import asyncpg
from danos_contracts import Envelope, new_id

from danos_data.providers import Candle

log = logging.getLogger("danos.data.store")


class TimescaleStore:
    """Owns the connection pool. One instance per process."""

    def __init__(self, dsn: str, *, min_size: int = 2, max_size: int = 8) -> None:
        self._dsn = dsn
        self._min = min_size
        self._max = max_size
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                self._dsn, min_size=self._min, max_size=self._max
            )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            msg = "TimescaleStore.connect() was never awaited"
            raise RuntimeError(msg)
        return self._pool

    async def healthy(self) -> bool:
        try:
            async with self.pool.acquire() as conn:
                return bool(await conn.fetchval("SELECT 1") == 1)
        except Exception:  # noqa: BLE001 - health checks never raise
            log.exception("store health check failed")
            return False

    async def write_candles(
        self,
        *,
        symbol: str,
        venue: str,
        timeframe: str,
        candles: Sequence[Candle],
    ) -> str:
        """Insert a window and return the snapshot_id that identifies it."""
        if not candles:
            msg = "refusing to write an empty candle window"
            raise ValueError(msg)

        snapshot_id = new_id()
        rows = [
            (
                c.ts,
                symbol,
                venue,
                timeframe,
                c.open,
                c.high,
                c.low,
                c.close,
                c.volume,
                snapshot_id,
            )
            for c in candles
        ]

        async with self.pool.acquire() as conn, conn.transaction():
            await conn.executemany(
                """
                INSERT INTO candles
                    (ts, symbol, venue, timeframe, open, high, low, close, volume, snapshot_id)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                ON CONFLICT (symbol, timeframe, venue, ts) DO UPDATE SET
                    open        = EXCLUDED.open,
                    high        = EXCLUDED.high,
                    low         = EXCLUDED.low,
                    close       = EXCLUDED.close,
                    volume      = EXCLUDED.volume,
                    snapshot_id = EXCLUDED.snapshot_id
                """,
                rows,
            )
        return snapshot_id

    async def write_event(self, envelope: Envelope[Any]) -> None:
        """Append to the audit log.

        NEVER swallows. The events table is the product: replay, forensics and
        the promotion gates all read from it, so a dropped row is a hole in the
        evidence that DanOS works. A caller that cannot write an event must not
        publish it either.
        """
        payload: dict[str, Any] = envelope.payload.model_dump(mode="json")
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO events (ts, id, event, trace_id, producer, payload)
                VALUES ($1,$2,$3,$4,$5,$6::jsonb)
                ON CONFLICT (id, ts) DO NOTHING
                """,
                envelope.ts,
                envelope.id,
                envelope.event,
                envelope.trace_id,
                envelope.producer,
                json.dumps(payload),
            )

    async def fetch_snapshot(self, snapshot_id: str) -> list[Candle]:
        """Resolve a pointer back to its bars. This is what makes the bus cheap."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT ts, open, high, low, close, volume
                FROM candles WHERE snapshot_id = $1 ORDER BY ts
                """,
                snapshot_id,
            )
        return [
            Candle(
                ts=r["ts"],
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume"],
            )
            for r in rows
        ]

    async def trace(self, trace_id: str) -> list[dict[str, Any]]:
        """The forensic query. Every event in one decision chain, in order.

        This is the query `events_trace_idx` and compress_segmentby='trace_id'
        exist for. It must stay fast on a table that is never deleted from.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ts, event, producer, payload FROM events "
                "WHERE trace_id = $1 ORDER BY ts, id",
                trace_id,
            )
        return [dict(r) for r in rows]
