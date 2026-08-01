"""The backtest harness: a historical tape through the REAL pipeline.

    for each step in the tape:
        advance the window ──► Pipeline.tick() ──► ReplayBroker
                                                        │
                                                        └─ fills on the NEXT
                                                           bar, never this one

IT REUSES `Pipeline`, IT DOES NOT REIMPLEMENT IT. A backtest that runs its own
simplified version of the decision path measures a system nobody ships. Every
guard the live desk applies - the L3 mandate, the divergence veto, the exposure
cap, the token governor - applies here too, which is why a backtest can come
back with "0 trades: the mandate refused all of them" and that is a REAL and
useful result rather than a broken harness.

THE THREE WAYS A HARNESS LIKE THIS LIES, and what stops each here:

  look-ahead   ReplayBroker fills against the NEXT bar's open, and when a bar
               spans both stop and target the STOP wins. Both already enforced
               and tested in the broker.

  free money   costs are REQUIRED, not defaulted to zero. A backtest without
               spread and commission is a fantasy with a decimal point.

  hindsight    the window is sliced forward only. `_window_at` never returns a
               bar the decision could not have seen.

The strategy is INGESTED, not baked in. Nothing here imports danos_slk; a
strategy shapes the tape and the mandate that get passed in.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from danos_broker import ReplayBroker
from danos_data.providers import Candle

from danos_runner.metrics import BacktestReport, analyse
from danos_runner.pipeline import Pipeline

log = logging.getLogger("danos.runner.backtest")


class BacktestError(RuntimeError):
    """The harness cannot produce an honest result."""


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    """How much history each decision sees, and how far the tape advances.

    `warmup_bars` is not cosmetic: a decision made on 20 bars when production
    gives it 500 is not the same decision, and a backtest that starts at bar 1
    measures the warm-up rather than the strategy.
    """

    warmup_bars: int = 500
    step_bars: int = 1
    starting_balance: Decimal = Decimal(10_000)

    def __post_init__(self) -> None:
        if self.warmup_bars < 2:
            msg = "warmup_bars must be at least 2"
            raise ValueError(msg)
        if self.step_bars < 1:
            msg = "step_bars must be at least 1"
            raise ValueError(msg)


class WindowedProvider:
    """A MarketData provider over a fixed historical tape.

    Serves only bars at or before the cursor. This is the harness's single
    defence against hindsight: the provider CANNOT return a bar the decision
    should not have seen, so no amount of downstream sloppiness can leak the
    future in.
    """

    name = "backtest-window"

    def __init__(self, tapes: dict[str, list[Candle]], *, warmup: int) -> None:
        if not tapes:
            msg = "no tapes supplied; there is nothing to replay"
            raise BacktestError(msg)
        self._tapes = tapes
        self._cursor = warmup
        self.is_healthy = True

    @property
    def cursor(self) -> int:
        return self._cursor

    def advance(self, by: int) -> None:
        self._cursor += by

    def exhausted(self) -> bool:
        return all(self._cursor >= len(bars) for bars in self._tapes.values())

    async def healthy(self) -> bool:
        return self.is_healthy

    async def fetch_bars(self, symbol: str, timeframe: str, limit: int) -> list[Candle]:
        bars = self._tapes.get(symbol, [])
        # `:cursor` and never `:cursor + 1`. Off by one here is look-ahead bias
        # and it is invisible in the results - it just makes them better.
        return bars[: self._cursor][-limit:]


async def run_backtest(
    pipeline: Pipeline,
    provider: WindowedProvider,
    broker: ReplayBroker,
    *,
    config: BacktestConfig,
    tape_length: int,
) -> BacktestReport:
    """Step the tape through the pipeline and reduce the result.

    The broker's tape advances in lockstep with the provider's window, so a
    fill lands on the bar after the decision - which is the earliest bar the
    order could really have touched.
    """
    steps = 0
    while not provider.exhausted() and provider.cursor < tape_length:
        # The nominal time of this step is the last bar the window can see.
        # Passed to tick() so anything session-aware reasons about the tape's
        # clock rather than today's.
        now = _window_end(provider)
        await pipeline.tick(now)

        provider.advance(config.step_bars)
        for symbol in broker.symbols():
            for _ in range(config.step_bars):
                broker.advance(symbol)
        steps += 1

    log.info("backtest finished: %s steps, %s trades", steps, len(broker.stats.trades))
    return analyse(
        broker.stats.trades,
        starting_balance=config.starting_balance,
        bars_replayed=broker.stats.bars_replayed,
        slippage_samples=broker.stats.slippage_samples,
    )


def _window_end(provider: WindowedProvider) -> datetime:
    """The timestamp of the newest bar the window currently exposes."""
    newest: datetime | None = None
    for bars in provider._tapes.values():  # noqa: SLF001 - same module's data
        visible = bars[: provider.cursor]
        if visible and (newest is None or visible[-1].ts > newest):
            newest = visible[-1].ts
    if newest is None:
        msg = "the window exposes no bars; warmup is longer than the tape"
        raise BacktestError(msg)
    return newest
