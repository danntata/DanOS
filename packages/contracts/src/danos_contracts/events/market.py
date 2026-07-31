"""Market data events.

POINTERS, NOT CARGO. The bus carries an id and a few scalars; the 500-bar window
lives in TimescaleDB and consumers fetch it by snapshot_id. Putting full windows
on Redis for 40 symbols every 15 minutes is 1-3 GB, not the ~200 MB budgeted, and
with maxmemory-policy noeviction a full bus rejects writes rather than degrading.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from danos_contracts.enums import AssetClass


class MarketSnapshot(BaseModel):
    """A pointer to a window of bars that has been written to TimescaleDB."""

    EVENT: ClassVar[str] = "market.snapshot.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: str = Field(description="Fetch the full window from candles by this id")
    symbol: str
    asset_class: AssetClass
    venue: str = Field(description="e.g. 'ICMarketsSC-Demo'")
    timeframe: str = Field(description="e.g. '5m', '1h', '1d'")

    bar_count: int = Field(gt=0, description="How many bars were written")
    first_bar_ts: datetime
    last_bar_ts: datetime

    # Small scalars consumers commonly need without a round-trip.
    last_close: Decimal
    session_open: bool = Field(description="False on weekends and market holidays")

    # Auxiliary context, cheap to carry, expensive to re-derive.
    spread_bps: float | None = None
    realised_vol_pct: float | None = None


class MarketStale(BaseModel):
    """Emitted when the data service cannot refresh a symbol.

    Three consecutive of these for a symbol is a FORECAST_STALENESS demotion trigger.
    """

    EVENT: ClassVar[str] = "market.stale.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    timeframe: str
    last_good_ts: datetime
    consecutive_failures: int = Field(ge=1)
    reason: str
