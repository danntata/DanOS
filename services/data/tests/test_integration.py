"""Integration tests against the REAL TimescaleDB and Redis.

Skipped automatically when the containers are not up, so the unit suite stays
fast and hermetic. But these are the ones that catch what fakes cannot: SQL that
does not compile, an ON CONFLICT clause that does not match the actual primary
key, XINFO output shapes, and whether the trace query the whole audit story
depends on actually returns rows.

Run the stack first:  docker compose up -d
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from danos_contracts import AssetClass, Envelope, HealthState, new_trace
from danos_contracts.events import MarketSnapshot, SystemHealth
from danos_data.bus import AuditedBus, RedisBus
from danos_data.providers import Candle
from danos_data.store import TimescaleStore

pytestmark = pytest.mark.integration


def _dsn() -> str:
    pw = os.environ.get("DANOS_DB_PASSWORD", "")
    user = os.environ.get("DANOS_DB_USER", "danos")
    db = os.environ.get("DANOS_DB_NAME", "danos")
    port = os.environ.get("DANOS_DB_PORT", "5432")
    return f"postgresql://{user}:{pw}@127.0.0.1:{port}/{db}"


def _redis_url() -> str:
    return f"redis://127.0.0.1:{os.environ.get('DANOS_REDIS_PORT', '6379')}/0"


@pytest.fixture
async def store() -> AsyncIterator[TimescaleStore]:
    s = TimescaleStore(_dsn())
    try:
        await s.connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"TimescaleDB not reachable: {type(exc).__name__}")
    yield s
    await s.close()


@pytest.fixture
async def bus() -> AsyncIterator[RedisBus]:
    b = RedisBus(_redis_url(), maxlen=1000)
    try:
        await b.connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis not reachable: {type(exc).__name__}")
    yield b
    await b.close()


def candles(symbol_seed: int = 0, n: int = 10) -> list[Candle]:
    base = datetime(2026, 7, 15, tzinfo=UTC)
    return [
        Candle(
            ts=base + timedelta(minutes=5 * i),
            open=Decimal(3350 + i + symbol_seed),
            high=Decimal(3355 + i + symbol_seed),
            low=Decimal(3345 + i + symbol_seed),
            close=Decimal(3352 + i + symbol_seed),
            volume=Decimal(100),
        )
        for i in range(n)
    ]


class TestStore:
    async def test_healthy(self, store: TimescaleStore) -> None:
        assert await store.healthy()

    async def test_write_and_read_back_a_window(self, store: TimescaleStore) -> None:
        sid = await store.write_candles(
            symbol="TESTFX", venue="pytest", timeframe="5m", candles=candles()
        )
        got = await store.fetch_snapshot(sid)
        assert len(got) == 10
        assert got[0].ts < got[-1].ts, "must come back in time order"

    async def test_overlapping_windows_are_idempotent(self, store: TimescaleStore) -> None:
        """500 bars every 15 minutes re-delivers ~495 you already have. Writing
        the same window twice must not duplicate rows."""
        bars = candles(symbol_seed=1)
        await store.write_candles(symbol="TESTIDEM", venue="pytest", timeframe="5m", candles=bars)
        sid2 = await store.write_candles(
            symbol="TESTIDEM", venue="pytest", timeframe="5m", candles=bars
        )
        # The second write re-tags the same rows, so all 10 carry the new id.
        assert len(await store.fetch_snapshot(sid2)) == 10

    async def test_a_forming_bar_updates_rather_than_conflicts(self, store: TimescaleStore) -> None:
        """A candle's final values legitimately change while it is still forming,
        so ON CONFLICT DO UPDATE, not DO NOTHING."""
        first = candles(symbol_seed=2, n=3)
        await store.write_candles(symbol="TESTFORM", venue="pytest", timeframe="5m", candles=first)

        revised = list(first)
        revised[-1] = Candle(
            ts=first[-1].ts,
            open=first[-1].open,
            high=Decimal(9999),
            low=first[-1].low,
            close=Decimal(9998),
            volume=first[-1].volume,
        )
        sid = await store.write_candles(
            symbol="TESTFORM", venue="pytest", timeframe="5m", candles=revised
        )
        got = await store.fetch_snapshot(sid)
        assert got[-1].high == Decimal(9999), "the freshest read must win"

    async def test_empty_window_is_refused(self, store: TimescaleStore) -> None:
        with pytest.raises(ValueError, match="empty"):
            await store.write_candles(symbol="X", venue="pytest", timeframe="5m", candles=[])

    async def test_event_write_and_trace_query(self, store: TimescaleStore) -> None:
        """The forensic query. This is what events_trace_idx exists for."""
        trace = new_trace()
        snap = MarketSnapshot(
            snapshot_id="snap-trace-test",
            symbol="TESTTRACE",
            asset_class=AssetClass.METAL,
            venue="pytest",
            timeframe="5m",
            bar_count=10,
            first_bar_ts=datetime(2026, 7, 15, tzinfo=UTC),
            last_bar_ts=datetime(2026, 7, 15, 1, tzinfo=UTC),
            last_close=Decimal("3352"),
            session_open=True,
        )
        health = SystemHealth(
            service="data", state=HealthState.OK, detail="ok", checked_at=datetime.now(UTC)
        )
        await store.write_event(Envelope.wrap(snap, trace_id=trace, producer="pytest@0"))
        await store.write_event(Envelope.wrap(health, trace_id=trace, producer="pytest@0"))

        chain = await store.trace(trace)
        assert len(chain) == 2
        assert {r["event"] for r in chain} == {"market.snapshot.v1", "system.health.v1"}

    async def test_duplicate_event_id_is_ignored_not_an_error(self, store: TimescaleStore) -> None:
        """A retried cycle must not blow up on the audit write."""
        trace = new_trace()
        health = SystemHealth(
            service="data", state=HealthState.OK, detail="dup", checked_at=datetime.now(UTC)
        )
        env = Envelope.wrap(health, trace_id=trace, producer="pytest@0")
        await store.write_event(env)
        await store.write_event(env)
        assert len(await store.trace(trace)) == 1


class TestBus:
    async def test_healthy(self, bus: RedisBus) -> None:
        assert await bus.healthy()

    async def test_publish_returns_a_stream_id(self, bus: RedisBus) -> None:
        health = SystemHealth(
            service="data", state=HealthState.OK, detail="x", checked_at=datetime.now(UTC)
        )
        msg_id = await bus.publish(
            "test.publish.v1", Envelope.wrap(health, trace_id=new_trace(), producer="pytest@0")
        )
        assert "-" in msg_id

    async def test_unknown_stream_has_no_lag_rather_than_an_error(self, bus: RedisBus) -> None:
        """No stream means no consumers, which is zero lag, not a failure."""
        assert await bus.group_lags("test.stream.that.does.not.exist.v1") == {}

    async def test_group_lag_is_reported(self, bus: RedisBus) -> None:
        stream = "test.lag.v1"
        await bus.client.delete(stream)
        await bus.ensure_group(stream, "testgroup")

        health = SystemHealth(
            service="data", state=HealthState.OK, detail="lag", checked_at=datetime.now(UTC)
        )
        for _ in range(3):
            await bus.publish(
                stream, Envelope.wrap(health, trace_id=new_trace(), producer="pytest@0")
            )

        lags = await bus.group_lags(stream)
        assert "testgroup" in lags
        assert lags["testgroup"] == 3, "three unread entries"
        await bus.client.delete(stream)

    async def test_ensure_group_is_idempotent(self, bus: RedisBus) -> None:
        stream = "test.idem.v1"
        await bus.ensure_group(stream, "g1")
        await bus.ensure_group(stream, "g1")  # BUSYGROUP must be tolerated
        await bus.client.delete(stream)


class TestAuditedBus:
    async def test_publishing_writes_the_audit_row_first(
        self, store: TimescaleStore, bus: RedisBus
    ) -> None:
        audited = AuditedBus(bus, store)
        trace = new_trace()
        health = SystemHealth(
            service="data", state=HealthState.OK, detail="audited", checked_at=datetime.now(UTC)
        )
        await audited.publish(
            "test.audited.v1", Envelope.wrap(health, trace_id=trace, producer="pytest@0")
        )

        chain = await store.trace(trace)
        assert len(chain) == 1, "every published event must leave an audit row"

    async def test_a_failed_audit_write_prevents_publication(
        self, store: TimescaleStore, bus: RedisBus
    ) -> None:
        """An event on the wire with no audit row is a decision the system took
        and cannot account for."""

        class BrokenStore(TimescaleStore):
            async def write_event(self, envelope: Envelope[Any]) -> None:
                msg = "audit log unavailable"
                raise RuntimeError(msg)

        broken = BrokenStore(_dsn())
        audited = AuditedBus(bus, broken)
        stream = "test.audit.fail.v1"
        await bus.client.delete(stream)

        health = SystemHealth(
            service="data", state=HealthState.OK, detail="x", checked_at=datetime.now(UTC)
        )
        with pytest.raises(RuntimeError, match="audit log unavailable"):
            await audited.publish(
                stream, Envelope.wrap(health, trace_id=new_trace(), producer="pytest@0")
            )

        assert await bus.client.exists(stream) == 0, "nothing may reach the stream"
