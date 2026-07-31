"""Structure: sweeps, breaks, structural points, and the range cycle.

THE DISTINCTION EVERYTHING RESTS ON:

    SWEEP   wick trades through the extreme, body closes back inside
            -> the extreme SURVIVES. Source claims ~90% chance price then
               rotates back to use it.

    BREAK   body CLOSES beyond the extreme
            -> the extreme RELOCATES.

        sweep                          break
        ┌─┐  wick out, close back      ┌─┐
        │ │                            │ │  close beyond
     ───┼─┼───  level              ────┼─┼──── level
        └─┘                            └─┘
                                        ▼

STRUCTURAL POINTS: a higher low in a bull leg, a lower high in a bear leg. These
are also internal range liquidity - the pools early traders get consumed at.

    One structural point broken -> weak extreme confirmed.
    Two structural points broken -> trend flip.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from danos_slk.bars import Bar, Series


class Direction(StrEnum):
    BULLISH = "bullish"
    BEARISH = "bearish"


class LiquidityKind(StrEnum):
    """In a bull market every high is EXTERNAL and every low is INTERNAL.
    In a bear market it inverts.

    The delivery law:
        external taken -> expect REVERSAL / retracement
        internal taken -> expect EXPANSION / continuation
    """

    INTERNAL = "internal"
    EXTERNAL = "external"


@dataclass(frozen=True, slots=True)
class SweepOrBreak:
    index: int
    ts: datetime
    price: Decimal
    is_break: bool
    direction: Direction

    @property
    def is_sweep(self) -> bool:
        return not self.is_break

    @property
    def relocates_extreme(self) -> bool:
        """Only a body close moves the extreme."""
        return self.is_break


@dataclass(frozen=True, slots=True)
class StructuralPoint:
    index: int
    ts: datetime
    price: Decimal
    direction: Direction
    broken: bool = False

    @property
    def liquidity_kind(self) -> LiquidityKind:
        # A structural point is always internal range liquidity.
        return LiquidityKind.INTERNAL


@dataclass(frozen=True, slots=True)
class Range:
    """A range starts AND ends with a sweep plus a break.

    Bullish: strong low (protected, built by sweep+break) + weak high (the target).
    Bearish mirrors it. The strong extreme relocates on every new sweep+break.
    """

    direction: Direction
    strong_extreme: Decimal
    weak_extreme: Decimal
    strong_index: int
    weak_index: int

    @property
    def is_bullish(self) -> bool:
        return self.direction is Direction.BULLISH

    def classify(self, price: Decimal) -> LiquidityKind:
        """Which side of the range is this pool on?"""
        if self.is_bullish:
            return LiquidityKind.EXTERNAL if price >= self.weak_extreme else LiquidityKind.INTERNAL
        return LiquidityKind.EXTERNAL if price <= self.weak_extreme else LiquidityKind.INTERNAL


def classify_sweep_or_break(
    bar: Bar, level_price: Decimal, direction: Direction
) -> SweepOrBreak | None:
    """The core predicate. Did this bar sweep the level, break it, or neither?

    direction BULLISH means we are testing an upside extreme (a high);
    BEARISH means a downside extreme (a low).
    """
    if direction is Direction.BULLISH:
        if bar.high <= level_price:
            return None  # never reached it
        is_break = bar.close > level_price
    else:
        if bar.low >= level_price:
            return None
        is_break = bar.close < level_price

    return SweepOrBreak(
        index=-1,
        ts=bar.ts,
        price=level_price,
        is_break=is_break,
        direction=direction,
    )


def scan_sweeps_and_breaks(
    series: Series, level_price: Decimal, direction: Direction, start: int = 0
) -> list[SweepOrBreak]:
    events: list[SweepOrBreak] = []
    for i in range(start, len(series)):
        result = classify_sweep_or_break(series[i], level_price, direction)
        if result is not None:
            events.append(
                SweepOrBreak(
                    index=i,
                    ts=result.ts,
                    price=result.price,
                    is_break=result.is_break,
                    direction=result.direction,
                )
            )
    return events


def find_structural_points(
    series: Series, direction: Direction, width: int = 1
) -> list[StructuralPoint]:
    """Higher lows in a bull leg, lower highs in a bear leg.

    Uses the WICK series, not closes: a structural point is a swing extreme that
    price actually reached, and it is the pool that gets swept.
    """
    if width < 1:
        msg = "width must be >= 1"
        raise ValueError(msg)

    points: list[StructuralPoint] = []
    values = series.lows if direction is Direction.BULLISH else series.highs

    for i in range(len(values)):
        left = values[max(0, i - width) : i]
        right = values[i + 1 : i + 1 + width]
        if not left or not right:
            continue
        if direction is Direction.BULLISH:
            is_swing = all(v > values[i] for v in left) and all(v > values[i] for v in right)
        else:
            is_swing = all(v < values[i] for v in left) and all(v < values[i] for v in right)
        if is_swing:
            points.append(
                StructuralPoint(index=i, ts=series[i].ts, price=values[i], direction=direction)
            )

    # Keep only points that actually progress: higher lows / lower highs.
    progressing: list[StructuralPoint] = []
    for p in points:
        if not progressing:
            progressing.append(p)
            continue
        last = progressing[-1]
        if (
            direction is Direction.BULLISH
            and p.price > last.price
            or direction is Direction.BEARISH
            and p.price < last.price
        ):
            progressing.append(p)
    return progressing


def count_broken_structural_points(
    series: Series, points: list[StructuralPoint]
) -> list[StructuralPoint]:
    """Mark points a later bar CLOSED through. Body close only."""
    out: list[StructuralPoint] = []
    for p in points:
        broken = False
        for bar in list(series)[p.index + 1 :]:
            if p.direction is Direction.BULLISH and bar.close < p.price:
                broken = True
                break
            if p.direction is Direction.BEARISH and bar.close > p.price:
                broken = True
                break
        out.append(
            StructuralPoint(
                index=p.index, ts=p.ts, price=p.price, direction=p.direction, broken=broken
            )
        )
    return out


def trend_state(points: list[StructuralPoint]) -> str:
    """Source rule, verbatim:

    one structural point broken  -> weak extreme confirmed
    two structural points broken -> trend flip
    """
    broken = sum(1 for p in points if p.broken)
    if broken == 0:
        return "intact"
    if broken == 1:
        return "weak_extreme_confirmed"
    return "trend_flip"
