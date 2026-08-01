"""What Mission Control is allowed to know, and how old it is.

THE RULE THIS MODULE EXISTS TO ENFORCE: an empty dashboard must never render as
a healthy one.

The tempting shape is `latest_mode() -> ExecutionMode` returning DEMO when the
table is empty, `budget() -> spent 0.00` when the governor has never reported.
Every panel then reads green on a system that is not running at all, and the
operator learns that green means nothing. So every reading here is a `Reading`:
a value, the moment it was produced, and whether anything produced it at all.
The renderer cannot show a number without also being handed its age.

READ-ONLY BY CONSTRUCTION. This service issues SELECTs. It cannot place an
order, change a mode, or write to the vault - the dashboard is a window, and a
window that can also steer is a second, untested control plane.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger("danos.dashboard.readmodel")

# Past this, a reading is stale enough that showing it as current would be a
# lie. Chosen as four times the 15-minute scan cadence: one missed cycle is
# noise, four in a row is a stopped system.
DEFAULT_STALE_AFTER = timedelta(minutes=60)


@dataclass(frozen=True, slots=True)
class Reading[T]:
    """A value AND its provenance. There is no way to get one without the other."""

    value: T | None
    observed_at: datetime | None
    stale_after: timedelta = DEFAULT_STALE_AFTER

    @property
    def present(self) -> bool:
        return self.value is not None and self.observed_at is not None

    def age(self, now: datetime | None = None) -> timedelta | None:
        if self.observed_at is None:
            return None
        return (now or datetime.now(UTC)) - self.observed_at

    def is_stale(self, now: datetime | None = None) -> bool:
        """Absent counts as stale.

        'We have never heard from this' and 'we have not heard recently' are
        different diagnoses but the same instruction: do not trust the number.
        """
        age = self.age(now)
        if age is None:
            return True
        return age > self.stale_after

    def status(self, now: datetime | None = None) -> str:
        """What the panel should render. Never 'ok' without fresh evidence."""
        if not self.present:
            return "absent"
        return "stale" if self.is_stale(now) else "live"

    @classmethod
    def missing(cls, stale_after: timedelta = DEFAULT_STALE_AFTER) -> Reading[T]:
        return cls(value=None, observed_at=None, stale_after=stale_after)


@dataclass(frozen=True, slots=True)
class DeskState:
    mode: str
    equity: Decimal | None
    peak_equity: Decimal | None
    open_positions: int
    demotion_reason: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetState:
    spent_usd: Decimal
    hard_cap_usd: Decimal
    debates: int
    denials: int
    exhausted: bool
    drift_pct: float | None

    @property
    def used_pct(self) -> float:
        if self.hard_cap_usd <= 0:
            return 0.0
        return min(100.0, float(self.spent_usd / self.hard_cap_usd) * 100.0)


@dataclass(frozen=True, slots=True)
class DecisionRow:
    ts: datetime
    symbol: str
    outcome: str
    action: str | None
    confidence: float
    size_multiplier: float
    veto_reason: str | None
    trace_id: str


@dataclass(frozen=True, slots=True)
class SymbolFreshness:
    symbol: str
    last_forecast_at: datetime | None
    consecutive_failures: int
    reason: str | None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything one dashboard render needs, gathered at one instant."""

    generated_at: datetime
    desk: Reading[DeskState]
    budget: Reading[BudgetState]
    decisions: list[DecisionRow] = field(default_factory=list)
    freshness: list[SymbolFreshness] = field(default_factory=list)
    rejections: list[dict[str, Any]] = field(default_factory=list)
    event_counts: dict[str, int] = field(default_factory=dict)

    @property
    def any_data(self) -> bool:
        """False on a system that has never run. The renderer leads with this
        rather than drawing empty gauges that look like calm ones."""
        return bool(
            self.desk.present
            or self.budget.present
            or self.decisions
            or self.freshness
            or self.event_counts
        )

    def worst_status(self, now: datetime | None = None) -> str:
        """The headline. Degrades to the WORST panel, never averages.

        An average would let a live data feed mask a dead desk.
        """
        if not self.any_data:
            return "absent"
        statuses = {self.desk.status(now), self.budget.status(now)}
        for bad in ("absent", "stale"):
            if bad in statuses:
                return bad
        return "live"


@runtime_checkable
class DashboardSource(Protocol):
    """Where a Snapshot comes from. A Protocol so the page can be built and
    tested without a database anywhere near it."""

    async def snapshot(self) -> Snapshot: ...  # pragma: no cover - protocol

    async def trace(self, trace_id: str) -> list[dict[str, Any]]: ...  # pragma: no cover
