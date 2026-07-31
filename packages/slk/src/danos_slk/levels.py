"""Key levels: A-shape, V-shape, open-close. Identified on CLOSING prices.

    A-SHAPE (peak of closes)          V-SHAPE (trough of closes)
         ●                                  ●       ●
        ╱ ╲          default: SELL           ╲     ╱     default: BUY
       ●   ●                                  ●   ●
                                               ╲ ╱
                                                ●

    OPEN-CLOSE: two consecutive bodies that overlap. Polarity: either.

THE POLARITY-FLIP RULE (the system's core mechanic):

    A level broken by an impulsive move that CLOSES BEYOND IT AS A BODY flips.
    An A-shape becomes a buy level; a V-shape becomes a sell level. Price returns
    to the disrespected level and continues in the new direction.

A wick through a level is NOT a break. Only a body close flips polarity. That
distinction is the difference between an entry and a stop-out, and it is why
`bars.py` keeps the body and wick views separate.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from danos_slk.bars import Bar, Series


class LevelKind(StrEnum):
    A_SHAPE = "a_shape"
    V_SHAPE = "v_shape"
    OPEN_CLOSE = "open_close"


class Polarity(StrEnum):
    SELL = "sell"
    BUY = "buy"
    EITHER = "either"


@dataclass(frozen=True, slots=True)
class KeyLevel:
    kind: LevelKind
    price: Decimal
    ts: datetime
    index: int
    polarity: Polarity

    flipped: bool = False
    disrespect_count: int = 0
    sponsored_a_move: bool = False
    overlaps_imbalance: bool = False

    # Open-close levels span a small band rather than a single price.
    band_low: Decimal | None = None
    band_high: Decimal | None = None

    @property
    def is_band(self) -> bool:
        return self.band_low is not None and self.band_high is not None

    def contains(self, price: Decimal) -> bool:
        if self.is_band:
            assert self.band_low is not None and self.band_high is not None
            return self.band_low <= price <= self.band_high
        return price == self.price

    @property
    def validity(self) -> int:
        """0-3. The source's three validity boosters, no more.

        Rises with: having sponsored a prior move, disrespect count, and
        overlapping an imbalance. Deliberately not a tuned score - the source
        gives three binary factors and inventing weights would be fabrication.
        """
        return (
            int(self.sponsored_a_move)
            + int(self.disrespect_count > 0)
            + int(self.overlaps_imbalance)
        )

    def flip(self) -> KeyLevel:
        """Apply the polarity-flip rule. A-shape -> buy, V-shape -> sell."""
        new_polarity = {
            Polarity.SELL: Polarity.BUY,
            Polarity.BUY: Polarity.SELL,
            Polarity.EITHER: Polarity.EITHER,
        }[self.polarity]
        return replace(
            self,
            polarity=new_polarity,
            flipped=True,
            disrespect_count=self.disrespect_count + 1,
        )


def _is_peak(closes: tuple[Decimal, ...], i: int, width: int) -> bool:
    left = closes[max(0, i - width) : i]
    right = closes[i + 1 : i + 1 + width]
    if not left or not right:
        return False
    return all(c < closes[i] for c in left) and all(c < closes[i] for c in right)


def _is_trough(closes: tuple[Decimal, ...], i: int, width: int) -> bool:
    left = closes[max(0, i - width) : i]
    right = closes[i + 1 : i + 1 + width]
    if not left or not right:
        return False
    return all(c > closes[i] for c in left) and all(c > closes[i] for c in right)


def find_swing_levels(series: Series, width: int = 1) -> list[KeyLevel]:
    """A-shapes and V-shapes on the CLOSING-price series.

    `width` is how many closes either side must be lower (peak) or higher
    (trough). width=1 is the raw line-chart reading from the source; larger
    values filter noise on lower timeframes.
    """
    if width < 1:
        msg = "width must be >= 1"
        raise ValueError(msg)

    closes = series.closes
    levels: list[KeyLevel] = []
    for i in range(len(closes)):
        if _is_peak(closes, i, width):
            levels.append(
                KeyLevel(
                    kind=LevelKind.A_SHAPE,
                    price=closes[i],
                    ts=series[i].ts,
                    index=i,
                    polarity=Polarity.SELL,
                )
            )
        elif _is_trough(closes, i, width):
            levels.append(
                KeyLevel(
                    kind=LevelKind.V_SHAPE,
                    price=closes[i],
                    ts=series[i].ts,
                    index=i,
                    polarity=Polarity.BUY,
                )
            )
    return levels


def find_open_close_levels(series: Series) -> list[KeyLevel]:
    """Two CONSECUTIVE candles whose bodies overlap.

    Worth building carefully: the source calls the missed open-close the single
    most expensive mistake in the system.

        "If, en route, two candles formed an open-close that later got engulfed,
         price will most likely return to THAT open-close, not to your V-shape
         extreme. Meanwhile you are there waiting for the V-shape key level..."
    """
    levels: list[KeyLevel] = []
    for i in range(len(series) - 1):
        a, b = series[i], series[i + 1]
        if not a.overlaps_body(b):
            continue
        band_low = max(a.body_low, b.body_low)
        band_high = min(a.body_high, b.body_high)
        levels.append(
            KeyLevel(
                kind=LevelKind.OPEN_CLOSE,
                price=(band_low + band_high) / 2,
                ts=b.ts,
                index=i + 1,
                polarity=Polarity.EITHER,
                band_low=band_low,
                band_high=band_high,
            )
        )
    return levels


def find_all_levels(series: Series, width: int = 1) -> list[KeyLevel]:
    levels = find_swing_levels(series, width) + find_open_close_levels(series)
    return sorted(levels, key=lambda level: (level.index, level.kind))


def broke_as_body(bar: Bar, level: KeyLevel) -> bool:
    """Did this bar CLOSE beyond the level? A wick through is not a break.

    This one predicate is the difference between a flip and a sweep.
    """
    if level.is_band:
        assert level.band_low is not None and level.band_high is not None
        return bar.close > level.band_high or bar.close < level.band_low
    if level.polarity is Polarity.SELL:
        return bar.close > level.price
    if level.polarity is Polarity.BUY:
        return bar.close < level.price
    return bar.close != level.price


def apply_flips(series: Series, levels: list[KeyLevel]) -> list[KeyLevel]:
    """Walk the series forward, flipping any level a later bar closes through.

    Levels are only tested against bars AFTER their own index - a level cannot
    be disrespected by a candle that predates it.
    """
    out: list[KeyLevel] = []
    for level in levels:
        current = level
        for bar in list(series)[level.index + 1 :]:
            if broke_as_body(bar, current):
                current = current.flip()
        out.append(current)
    return out
