"""Local demotion, and the mode write-ahead log.

    PROMOTION (shared, in the brain)    DEMOTION (local, in the desk)
      30 days of history                  evaluated every cycle
      human confirmation required         no human, no brain, no network
      cannot fire while orphaned  ✓       MUST fire while orphaned  ✓

A brake that lives in the garage is not a brake. If the brain dies during a
volatile hour and the desk blows its daily loss cap, the thing that demotes it
has to be running INSIDE the desk - which is precisely when a shared service is
unreachable.

THE WAL EXISTS FOR ONE SCENARIO:

    desk demotes while orphaned
      └─ writes mode.transition to Timescale... which is part of what is down
           └─ docker restarts the container
                └─ desk reads its last mode from a database it cannot reach
                     └─ comes back up AT THE MODE IT WAS DEMOTED FROM

So the WAL is written FIRST, to local disk, always. Timescale is best-effort.
On recovery the MORE RESTRICTIVE of (local, remote) wins - never the newer one,
because "newer" during a partition is not a well-defined idea, and being wrong
in the safe direction costs a promotion cycle while being wrong in the unsafe
direction costs money.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from danos_contracts import DemotionTrigger, ExecutionMode

log = logging.getLogger("danos.desk.demotion")


@dataclass(frozen=True, slots=True)
class DemotionThresholds:
    """From the mandate. Not tuned here - this module only compares."""

    daily_loss_cap: Decimal
    drawdown_ceiling_pct: float
    slippage_baseline_bps: float
    max_forecast_age_seconds: float
    max_bridge_staleness_seconds: float = 120.0
    max_broker_reject_rate: float = 0.10
    min_rejects_before_rate_counts: int = 20
    slippage_window: int = 20


@dataclass(frozen=True, slots=True)
class DeskObservation:
    """Everything demotion needs, gathered locally. No brain required."""

    realised_pnl_today: Decimal
    equity: Decimal
    peak_equity: Decimal
    recent_slippage_bps: tuple[float, ...]
    orders_attempted: int
    orders_rejected: int
    forecast_age_seconds: float
    bridge_staleness_seconds: float
    unhandled_exceptions: int = 0


def evaluate(obs: DeskObservation, thresholds: DemotionThresholds) -> DemotionTrigger | None:
    """Return the FIRST trigger that fires, or None.

    Ordered by how directly each one indicates money at risk. Returning the
    first rather than all of them keeps the alert legible: an operator woken at
    3am needs one reason, not a list.
    """
    if obs.realised_pnl_today <= -thresholds.daily_loss_cap:
        return DemotionTrigger.DAILY_LOSS_CAP

    if obs.peak_equity > 0:
        dd = float((obs.peak_equity - obs.equity) / obs.peak_equity) * 100.0
        if dd >= thresholds.drawdown_ceiling_pct:
            return DemotionTrigger.DRAWDOWN_CEILING

    window = obs.recent_slippage_bps[-thresholds.slippage_window :]
    if len(window) >= thresholds.slippage_window:
        median = sorted(window)[len(window) // 2]
        if median >= thresholds.slippage_baseline_bps * 2:
            return DemotionTrigger.SLIPPAGE_2X_BASELINE

    if obs.orders_attempted >= thresholds.min_rejects_before_rate_counts:
        rate = obs.orders_rejected / obs.orders_attempted
        if rate > thresholds.max_broker_reject_rate:
            return DemotionTrigger.BROKER_REJECT_RATE

    if obs.forecast_age_seconds > thresholds.max_forecast_age_seconds:
        return DemotionTrigger.FORECAST_STALENESS

    if obs.bridge_staleness_seconds > thresholds.max_bridge_staleness_seconds:
        return DemotionTrigger.BRIDGE_STALENESS

    if obs.unhandled_exceptions > 0:
        return DemotionTrigger.EXCEPTION_RATE_SPIKE

    return None


class ModeWAL:
    """Local, durable record of the desk's mode. Written before anything else.

    Deliberately a plain JSON file rather than anything clever: it must be
    readable and repairable by a human with a text editor during an incident,
    which is exactly when nothing else is working.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def read(self) -> ExecutionMode | None:
        if not self._path.exists():
            return None
        try:
            raw = json.loads(self._path.read_text())
            return ExecutionMode(raw["mode"])
        except (OSError, ValueError, KeyError):
            # A corrupt WAL must not crash the desk, but it must not be trusted
            # either. Unknown mode means the caller falls back to SHADOW.
            log.exception("mode WAL at %s is unreadable; treating as unknown", self._path)
            return None

    def write(
        self,
        mode: ExecutionMode,
        *,
        trigger: DemotionTrigger | None = None,
        while_orphaned: bool = False,
    ) -> None:
        payload = {
            "mode": mode.value,
            "trigger": trigger.value if trigger else None,
            "while_orphaned": while_orphaned,
            "written_at": datetime.now(UTC).isoformat(),
        }
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(self._path)  # atomic

    def reconcile_with(self, remote: ExecutionMode | None) -> ExecutionMode:
        """MORE RESTRICTIVE WINS. Never the newer one.

        During a partition "newer" is not well defined, and the two errors are
        not symmetric: resolving too restrictively costs a promotion cycle,
        resolving too permissively costs money.
        """
        local = self.read()
        if local is None and remote is None:
            return ExecutionMode.SHADOW  # unknown means the floor
        if local is None:
            assert remote is not None
            return remote
        if remote is None:
            return local
        return local if local.is_more_restrictive_than(remote) else remote


def apply_demotion(
    current: ExecutionMode,
    trigger: DemotionTrigger,
    *,
    wal: ModeWAL,
    orphaned: bool,
) -> ExecutionMode:
    """Drop ONE level and persist locally before anything else.

    One level, not straight to shadow: over-reacting is its own failure mode.
    Two demotions inside 24h is what drops to paper, and that is the caller's
    bookkeeping, not this function's.
    """
    new_mode = current.demote()
    wal.write(new_mode, trigger=trigger, while_orphaned=orphaned)
    log.warning(
        "DEMOTED %s -> %s on %s%s",
        current.value,
        new_mode.value,
        trigger.value,
        " (while orphaned)" if orphaned else "",
    )
    return new_mode
