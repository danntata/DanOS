"""Inducement: liquidity engineered close to the level you intend to trade.

THE SIGNATURE CONSTRUCTION, from the source:

    A candle creates a key level
      -> the NEXT candle trades close to it but does NOT tap it
      -> that candle's extreme becomes the inducement / internal range liquidity
      -> price sweeps it
      -> taps the level
      -> momentum

        ┌─┐                      level created here
        │ │
     ───┴─┴──────────────────── level
              ┌─┐               next candle: close, but no tap
              │ │  <- its extreme IS the inducement
              └─┘

THE DECISION RULE THIS FEEDS:

    inducement present -> price uses the BROKEN level
    inducement absent  -> price goes to the EXTREME (the original A/V)

Honest caveat the source itself gives: price sometimes taps a level with no
inducement at all and just runs. The inducement is what makes the setup
REPEATABLE, not what makes it possible.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from danos_slk.bars import Series
from danos_slk.levels import KeyLevel, Polarity
from danos_slk.structure import Direction


@dataclass(frozen=True, slots=True)
class Inducement:
    index: int
    ts: datetime
    price: Decimal
    level_price: Decimal
    distance: Decimal
    swept: bool = False
    swept_index: int | None = None

    @property
    def is_valid(self) -> bool:
        """An unswept inducement is a pool waiting to be taken, not a trigger."""
        return self.swept


def _approach_price(level: KeyLevel) -> Decimal:
    if level.is_band:
        assert level.band_low is not None and level.band_high is not None
        return level.band_low if level.polarity is Polarity.BUY else level.band_high
    return level.price


def find_inducement(
    series: Series,
    level: KeyLevel,
    *,
    proximity: Decimal,
    lookahead: int = 3,
) -> Inducement | None:
    """Find the candle that traded CLOSE to the level without tapping it.

    `proximity` is how near counts as "close" - in price units, so the caller
    scales it per instrument (pips for FX, points for metals). There is no
    universal constant here and inventing one would be fabrication.
    """
    if proximity <= 0:
        msg = "proximity must be positive"
        raise ValueError(msg)

    target = _approach_price(level)
    start = level.index + 1
    buying = level.polarity is Polarity.BUY

    for i in range(start, min(start + lookahead, len(series))):
        bar = series[i]

        if buying:
            # Approaching a buy level from above: did the low get close but not tap?
            reached = bar.low <= target
            distance = bar.low - target
            extreme = bar.high  # the pool sits above, at this candle's high
        else:
            reached = bar.high >= target
            distance = target - bar.high
            extreme = bar.low

        if reached:
            return None  # it tapped the level; there is no inducement to sweep
        if 0 < distance <= proximity:
            return Inducement(
                index=i,
                ts=bar.ts,
                price=extreme,
                level_price=target,
                distance=distance,
            )
    return None


def mark_swept(series: Series, inducement: Inducement, direction: Direction) -> Inducement:
    """Was the inducement pool actually taken? Wick is enough - this is a sweep."""
    for i in range(inducement.index + 1, len(series)):
        bar = series[i]
        taken = (
            bar.high >= inducement.price
            if direction is Direction.BULLISH
            else bar.low <= inducement.price
        )
        if taken:
            return Inducement(
                index=inducement.index,
                ts=inducement.ts,
                price=inducement.price,
                level_price=inducement.level_price,
                distance=inducement.distance,
                swept=True,
                swept_index=i,
            )
    return inducement


def target_selection(level: KeyLevel, inducement: Inducement | None) -> str:
    """The source's decision rule, isolated so it can be tested directly.

    "Inducement present -> price uses the BROKEN level.
     Inducement absent  -> price goes to the EXTREME."
    """
    if inducement is not None and inducement.is_valid:
        return "broken_level"
    return "extreme"
