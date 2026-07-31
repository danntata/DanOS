"""RedisBus and AuditedBus.

    AuditedBus.publish(envelope)
        │
        ├─ 1. store.write_event(envelope)   append-only audit log
        │      └─ fails? RAISE. Do not publish.
        │
        └─ 2. redis.XADD ... MAXLEN ~N      the hot path

ORDER IS DELIBERATE, and it is the same discipline as write-bars-before-publish.
The events table is the product: replay, forensics and the promotion gates all
read from it. An event that reached a consumer but never reached the audit log
is a decision the system took and cannot account for - which is precisely the
thing DanOS exists to make impossible.

Redis is bounded by MAXLEN, not by time. It is a coordination channel, not a
data store; Timescale holds the permanent record.
"""

from __future__ import annotations

import logging
from typing import Any

from danos_contracts import Envelope
from redis.asyncio import Redis

from danos_data.store import TimescaleStore

log = logging.getLogger("danos.data.bus")

DEFAULT_MAXLEN = 10_000


class RedisBus:
    """Pure Redis Streams. No audit responsibility - see AuditedBus."""

    def __init__(self, url: str, *, maxlen: int = DEFAULT_MAXLEN) -> None:
        self._url = url
        self._maxlen = maxlen
        self._client: Redis | None = None

    async def connect(self) -> None:
        if self._client is None:
            self._client = Redis.from_url(self._url, decode_responses=True)
            await self._client.ping()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> Redis:
        if self._client is None:
            msg = "RedisBus.connect() was never awaited"
            raise RuntimeError(msg)
        return self._client

    async def healthy(self) -> bool:
        try:
            return bool(await self.client.ping())
        except Exception:  # noqa: BLE001 - health checks never raise
            log.exception("bus health check failed")
            return False

    async def publish(self, stream: str, envelope: Envelope[Any]) -> str:
        # approximate=True lets Redis trim on radix-node boundaries, which is
        # dramatically cheaper than exact trimming and bounds memory just as well.
        message_id = await self.client.xadd(
            stream,
            {"envelope": envelope.model_dump_json()},
            maxlen=self._maxlen,
            approximate=True,
        )
        # xadd returns bytes OR str depending on decode_responses, which
        # connect() sets to True. Flipping that one flag would turn every
        # message id into bytes and break id comparison silently, so the
        # dependency is checked here rather than assumed.
        if not isinstance(message_id, str):
            msg = f"expected a decoded message id, got {type(message_id).__name__}"
            raise TypeError(msg)
        return message_id

    async def group_lags(self, stream: str) -> dict[str, int]:
        """Per-group lag via XINFO GROUPS.

        A None lag means Redis cannot compute it - the group's last-delivered id
        has already been trimmed away. Treated as maximally behind, because
        "I cannot tell" and "fine" are not the same answer when the alternative
        is filling a noeviction bus.
        """
        try:
            groups: list[dict[str, Any]] = await self.client.xinfo_groups(stream)
        except Exception as exc:  # noqa: BLE001
            # No stream yet means no consumers yet, which is zero lag, not an error.
            if "no such key" in str(exc).lower():
                return {}
            raise

        lags: dict[str, int] = {}
        for g in groups:
            raw = g.get("lag")
            lags[str(g.get("name"))] = 10**9 if raw is None else int(raw)
        return lags

    async def ensure_group(self, stream: str, group: str) -> None:
        """Create a consumer group, tolerating one that already exists."""
        try:
            await self.client.xgroup_create(stream, group, id="0", mkstream=True)
        except Exception as exc:  # noqa: BLE001
            if "BUSYGROUP" not in str(exc):
                raise


class AuditedBus:
    """Writes the audit record, THEN publishes. Never the other way round."""

    def __init__(self, bus: RedisBus, store: TimescaleStore) -> None:
        self._bus = bus
        self._store = store

    async def healthy(self) -> bool:
        return await self._bus.healthy() and await self._store.healthy()

    async def publish(self, stream: str, envelope: Envelope[Any]) -> str:
        # If this raises, the caller does not publish. That is the point: an
        # event on the wire with no audit row is an unaccountable decision.
        await self._store.write_event(envelope)
        return await self._bus.publish(stream, envelope)

    async def group_lags(self, stream: str) -> dict[str, int]:
        return await self._bus.group_lags(stream)
