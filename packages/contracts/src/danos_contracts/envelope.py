"""The wire envelope every DanOS event travels in.

    ┌─ Envelope ──────────────────────────────────────────────┐
    │ event      "forecast.kronos.v1"   topic + version       │
    │ id         ULID                   monotonic, sortable   │
    │ ts         UTC datetime           when it was produced  │
    │ trace_id   ULID                   THE audit primitive   │
    │ producer   "forecast@0.1.0"       who emitted it        │
    │ payload    <one of events/*>      the actual content    │
    └─────────────────────────────────────────────────────────┘

`trace_id` is the load-bearing field. One trace ties a market snapshot to a
forecast to a debate to an order intent to a rejection or a fill. "Why did it
take that trade in March" is a single indexed query against events.trace_id.

Versioning rule: a breaking change to a v1 model MINTS v2 as a new stream.
v1 events stay replayable forever. CI enforces this - see scripts/check_contracts.py.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from ulid import ULID

# PEP 695 generics (Python 3.12+). Pydantic 2.10+ handles these natively.


def new_id() -> str:
    """A fresh ULID. Monotonic within a millisecond, lexicographically sortable."""
    return str(ULID())


def utcnow() -> datetime:
    return datetime.now(UTC)


class Envelope[PayloadT: BaseModel](BaseModel):
    """Wraps every event on the Redis Streams spine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event: str = Field(description="Topic and version, e.g. 'forecast.kronos.v1'")
    id: str = Field(default_factory=new_id, description="ULID of this event")
    ts: datetime = Field(default_factory=utcnow)
    trace_id: str = Field(description="Ties a whole decision chain together")
    producer: str = Field(description="service@version that emitted this")
    payload: PayloadT

    @classmethod
    def wrap(
        cls,
        payload: PayloadT,
        *,
        trace_id: str,
        producer: str,
        event: str | None = None,
    ) -> Envelope[PayloadT]:
        """Wrap a payload, taking the topic from the payload class by default."""
        topic = event or getattr(type(payload), "EVENT", None)
        if topic is None:
            msg = (
                f"{type(payload).__name__} has no EVENT class attribute and no "
                f"explicit event was passed"
            )
            raise ValueError(msg)
        return cls(event=topic, trace_id=trace_id, producer=producer, payload=payload)


def new_trace() -> str:
    """Start a new decision chain. Called by the data service, once per cycle per symbol."""
    return new_id()
