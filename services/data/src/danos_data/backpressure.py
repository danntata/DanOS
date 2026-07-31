"""Consumer-lag backpressure. Shed cycles, never block, never drop.

THE FAILURE THIS PREVENTS:

Redis is configured `maxmemory-policy noeviction`, which is correct - a full bus
must REJECT writes rather than silently discard audit events. But that correctness
has a consequence: if a consumer falls behind and the stream grows to the memory
ceiling, the data service's writes start failing and the pipeline halts hard.

The slowest consumer is `council`: a single debate is 30-90 seconds. So a backlog
there is a question of WHEN, not IF.

    lag < warn        ──► publish normally
    warn <= lag < max ──► publish, emit DEGRADED health
    lag >= max        ──► SKIP THIS CYCLE, emit DEGRADED, do not block

Skipping a cycle is the right answer because market data is a sampled signal, not
a queue of work items. A snapshot we did not take is a snapshot we did not need -
the next cycle carries fresher bars anyway. Blocking would stall the fetch loop;
dropping silently would corrupt the audit trail. Shedding is the only option that
loses nothing that matters and says so out loud.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from danos_contracts import HealthState


class Decision(StrEnum):
    PUBLISH = "publish"
    PUBLISH_DEGRADED = "publish_degraded"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class LagReport:
    stream: str
    max_lag: int
    worst_group: str | None
    decision: Decision

    @property
    def health(self) -> HealthState:
        return HealthState.OK if self.decision is Decision.PUBLISH else HealthState.DEGRADED

    @property
    def should_publish(self) -> bool:
        return self.decision is not Decision.SKIP


@dataclass(frozen=True, slots=True)
class BackpressurePolicy:
    warn_lag: int = 50
    max_lag: int = 500

    def __post_init__(self) -> None:
        if self.warn_lag < 0 or self.max_lag <= self.warn_lag:
            msg = f"need 0 <= warn_lag ({self.warn_lag}) < max_lag ({self.max_lag})"
            raise ValueError(msg)

    def evaluate(self, stream: str, group_lags: dict[str, int]) -> LagReport:
        """Judge on the WORST consumer, not the average.

        Averaging would let a healthy fast consumer mask a stalled slow one,
        which is precisely the case this exists to catch.
        """
        if not group_lags:
            return LagReport(stream=stream, max_lag=0, worst_group=None, decision=Decision.PUBLISH)

        worst_group, max_lag = max(group_lags.items(), key=lambda kv: kv[1])

        if max_lag >= self.max_lag:
            decision = Decision.SKIP
        elif max_lag >= self.warn_lag:
            decision = Decision.PUBLISH_DEGRADED
        else:
            decision = Decision.PUBLISH

        return LagReport(
            stream=stream, max_lag=max_lag, worst_group=worst_group, decision=decision
        )


async def read_group_lags(redis_client: object, stream: str) -> dict[str, int]:
    """Pull per-consumer-group lag via XINFO GROUPS.

    Redis reports `lag` as entries added since the group's last-delivered id.
    A None lag means Redis cannot compute it (the group's id is no longer in the
    stream) - treated as maximally behind, because "I cannot tell" and "fine"
    are not the same answer when the alternative is filling the bus.
    """
    groups = await redis_client.xinfo_groups(stream)  # type: ignore[attr-defined]
    lags: dict[str, int] = {}
    for g in groups:
        name = g.get("name") if isinstance(g, dict) else g[b"name"]
        raw = g.get("lag") if isinstance(g, dict) else g.get(b"lag")
        key = name.decode() if isinstance(name, bytes) else str(name)
        lags[key] = 10**9 if raw is None else int(raw)
    return lags
