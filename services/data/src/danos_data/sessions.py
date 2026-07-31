"""Market sessions. FX runs 24/5, not 24/7.

This matters more than it looks. Removing crypto removed the only 24/7 venue, so
a data service that naively fetches on a cadence will spend every weekend pulling
stale bars, publishing snapshots nobody should act on, and burning provider quota
for nothing. Worse, the forecast service would happily produce edge scores from a
frozen tape.

    Sunday 17:00 NY  ─────────────────────────────►  Friday 17:00 NY
    │                                                              │
    └── open ──────────────────────────────────────────── close ───┘
              weekend: CLOSED, no fetch, no forecast, no signal

The strategy source uses New York as its chart reference and defines the Asian
session as 17:00 -> 00:00 NY, so that is the canonical timezone here rather than
the operator's local time.
"""

from __future__ import annotations

from datetime import datetime, time
from enum import StrEnum
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# FX week: opens Sunday evening NY, closes Friday evening NY.
_WEEK_OPEN_DAY = 6  # Sunday
_WEEK_OPEN_TIME = time(17, 0)
_WEEK_CLOSE_DAY = 4  # Friday
_WEEK_CLOSE_TIME = time(17, 0)


class Session(StrEnum):
    """Six 4H candles make the 24-hour cycle, two per session.

    Straight from the source: "Asian session = the last two 4H candles",
    with the Asian session indicator set to 17:00 -> 00:00 NY.
    """

    ASIAN = "asian"
    LONDON = "london"
    NEW_YORK = "new_york"
    CLOSED = "closed"


def is_market_open(ts: datetime) -> bool:
    """Is the FX/metals market open at this instant?

    Does not model exchange holidays: those vary by instrument and venue, and
    guessing them would be worse than the staleness detector already in place.
    A holiday shows up as stale bars, which raises MarketStale and eventually a
    FORECAST_STALENESS demotion. Failing that way is honest; a hardcoded holiday
    table that drifts a year later is not.
    """
    local = ts.astimezone(NY)
    weekday = local.weekday()  # Monday=0 .. Sunday=6
    clock = local.time()

    if weekday == _WEEK_CLOSE_DAY and clock >= _WEEK_CLOSE_TIME:
        return False
    if weekday == 5:  # Saturday
        return False
    return not (weekday == _WEEK_OPEN_DAY and clock < _WEEK_OPEN_TIME)


def current_session(ts: datetime) -> Session:
    """Which session are we in? Boundaries are the source's, in NY time."""
    if not is_market_open(ts):
        return Session.CLOSED

    hour = ts.astimezone(NY).hour
    if hour >= 17 or hour < 0:  # 17:00 -> 00:00
        return Session.ASIAN
    if hour < 8:  # 00:00 -> 08:00
        return Session.LONDON
    return Session.NEW_YORK  # 08:00 -> 17:00


def seconds_until_open(ts: datetime) -> int:
    """How long until the market reopens? 0 if already open.

    Used by the data service to sleep through the weekend rather than spinning
    on a 15-minute cadence for 48 hours.
    """
    if is_market_open(ts):
        return 0

    from datetime import timedelta

    probe = ts.astimezone(NY)
    for _ in range(72 * 4):  # up to 72h in 15-minute steps
        probe += timedelta(minutes=15)
        if is_market_open(probe):
            return int((probe - ts.astimezone(NY)).total_seconds())
    return 3600  # pragma: no cover - unreachable for a 24/5 market
