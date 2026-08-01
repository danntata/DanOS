"""Ports: the store and the bus, as Protocols.

The fetch loop is where session logic, backpressure, provider failures and
partial writes all meet. That is the code most worth testing exhaustively and the
code least worth needing live infrastructure to test.

So the loop depends on two narrow Protocols, and both have a real implementation
and an in-memory fake. The fakes are not mocks: they implement the same Protocol
and record real calls, so a passing unit test exercises the same branch a
production run does.

    DataService
        ├── MarketData   (providers.py)   fetch bars
        ├── SnapshotStore                 write bars, return a snapshot_id
        └── SnapshotBus                   publish the POINTER, read consumer lag
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from danos_contracts import Envelope

from danos_data.providers import Candle


@runtime_checkable
class SnapshotStore(Protocol):
    """Durable bar storage. Returns the id the bus will carry as a pointer."""

    async def write_candles(
        self,
        *,
        symbol: str,
        venue: str,
        timeframe: str,
        candles: Sequence[Candle],
    ) -> str: ...  # pragma: no cover - protocol

    async def fetch_snapshot(  # pragma: no cover - protocol
        self, snapshot_id: str
    ) -> list[Candle]: ...

    async def healthy(self) -> bool: ...  # pragma: no cover - protocol


@runtime_checkable
class SnapshotBus(Protocol):
    """The event spine. Carries pointers and scalars, never bulk payloads."""

    async def publish(  # pragma: no cover
        self, stream: str, envelope: Envelope[Any]
    ) -> str: ...

    async def group_lags(self, stream: str) -> dict[str, int]: ...  # pragma: no cover

    async def healthy(self) -> bool: ...  # pragma: no cover


class FakeStore:
    """In-memory store. Records what was written so tests can assert on it."""

    def __init__(self) -> None:
        self.writes: list[dict[str, object]] = []
        self.fail_with: Exception | None = None
        self.read_fail_with: Exception | None = None
        self.is_healthy = True
        self._counter = 0
        self._bars: dict[str, list[Candle]] = {}

    async def healthy(self) -> bool:
        return self.is_healthy

    async def write_candles(
        self,
        *,
        symbol: str,
        venue: str,
        timeframe: str,
        candles: Sequence[Candle],
    ) -> str:
        if self.fail_with is not None:
            raise self.fail_with
        self._counter += 1
        snapshot_id = f"snap-{self._counter:04d}"
        self.writes.append(
            {
                "snapshot_id": snapshot_id,
                "symbol": symbol,
                "venue": venue,
                "timeframe": timeframe,
                "count": len(candles),
            }
        )
        self._bars[snapshot_id] = list(candles)
        return snapshot_id

    async def fetch_snapshot(self, snapshot_id: str) -> list[Candle]:
        if self.read_fail_with is not None:
            raise self.read_fail_with
        # An unknown id returns empty rather than raising, matching Timescale:
        # a snapshot that was trimmed away is a normal condition, and the
        # caller must decide what to do about it.
        return list(self._bars.get(snapshot_id, []))

    def seed(self, snapshot_id: str, candles: Sequence[Candle]) -> None:
        """Place bars under an id without going through a write."""
        self._bars[snapshot_id] = list(candles)


class FakeBus:
    """In-memory bus. Lag is settable so backpressure can be driven from tests."""

    def __init__(self) -> None:
        self.published: list[tuple[str, Envelope[Any]]] = []
        self.lags: dict[str, dict[str, int]] = {}
        self.fail_with: Exception | None = None
        self.is_healthy = True

    async def healthy(self) -> bool:
        return self.is_healthy

    async def publish(self, stream: str, envelope: Envelope[Any]) -> str:
        if self.fail_with is not None:
            raise self.fail_with
        self.published.append((stream, envelope))
        return f"{len(self.published)}-0"

    async def group_lags(self, stream: str) -> dict[str, int]:
        return self.lags.get(stream, {})

    def set_lag(self, stream: str, group: str, lag: int) -> None:
        self.lags.setdefault(stream, {})[group] = lag
