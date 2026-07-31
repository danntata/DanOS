"""Bar primitives.

The strategy source draws a hard line that most indicator libraries blur:

    "Key levels are marked on CLOSING PRICES. Not wicks. Not order-block zones.
     The line chart is the identification tool."

So this module keeps two views of the same data deliberately separate:

    body view   open/close   -> IDENTIFIES levels and confirms breaks
    wick view   high/low     -> DETECTS sweeps and taps

Conflating them is the single most common way this system gets implemented wrong,
because a wick through a level looks identical to a break until you check which
series you are reading.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(0)

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    @property
    def is_bearish(self) -> bool:
        return self.close < self.open

    @property
    def body_high(self) -> Decimal:
        """Top of the body. The line-chart view of this bar's ceiling."""
        return max(self.open, self.close)

    @property
    def body_low(self) -> Decimal:
        return min(self.open, self.close)

    @property
    def body_size(self) -> Decimal:
        return abs(self.close - self.open)

    @property
    def range_size(self) -> Decimal:
        return self.high - self.low

    def overlaps_body(self, other: Bar) -> bool:
        """Do two bodies overlap? This is the open-close level construction:

        "Two consecutive candles whose open/close overlap."
        """
        return self.body_low <= other.body_high and other.body_low <= self.body_high

    def engulfs(self, other: Bar) -> bool:
        """Body engulfing, and per the source an engulfing IS a level break:

        "It's almost the same thing as saying price broke below a V-shape
         and closed below it as a body."
        """
        return (
            self.body_low <= other.body_low
            and self.body_high >= other.body_high
            and self.body_size > other.body_size
        )


class Series(Sequence[Bar]):
    """An ordered bar series with the two views the system needs."""

    __slots__ = ("_bars",)

    def __init__(self, bars: Sequence[Bar]) -> None:
        ordered = sorted(bars, key=lambda b: b.ts)
        if any(a.ts == b.ts for a, b in zip(ordered, ordered[1:], strict=False)):
            msg = "duplicate timestamps in series"
            raise ValueError(msg)
        self._bars: tuple[Bar, ...] = tuple(ordered)

    def __len__(self) -> int:
        return len(self._bars)

    def __getitem__(self, index: int) -> Bar:  # type: ignore[override]
        return self._bars[index]

    def __iter__(self) -> Iterator[Bar]:
        return iter(self._bars)

    @property
    def closes(self) -> tuple[Decimal, ...]:
        """The line chart. What levels are identified on."""
        return tuple(b.close for b in self._bars)

    @property
    def highs(self) -> tuple[Decimal, ...]:
        return tuple(b.high for b in self._bars)

    @property
    def lows(self) -> tuple[Decimal, ...]:
        return tuple(b.low for b in self._bars)

    def slice(self, start: int, end: int | None = None) -> Series:
        return Series(self._bars[start:end])
