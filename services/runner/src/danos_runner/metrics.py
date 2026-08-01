"""Backtest metrics, chosen to be hard to lie with.

MOST BACKTEST SUMMARIES REPORT THE WRONG THREE NUMBERS: total return, win
rate, and trade count. All three flatter a strategy that will ruin you.

  - A 70% win rate with one catastrophic loss is a LOSING strategy, and win
    rate alone calls it good.
  - Total return over a rising tape measures the tape.
  - 12 trades is not evidence of anything, and a percentage printed to one
    decimal place implies it is.

So this module reports expectancy per trade, max drawdown, the longest losing
streak, and - loudly - whether the sample is large enough to mean anything. The
number that kills an account is not the average loss, it is the worst run of
them while you are still convinced the system works.

NO NUMBER HERE IS ANNUALISED. Annualising a two-week backtest produces a figure
that is arithmetically defensible and completely fictional, and it is the single
most common way a harness like this gets misread.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from decimal import Decimal

from danos_broker.replay import ClosedTrade

# Below this, a win rate is a story about noise. Chosen as the point where a
# 50/50 process still produces a 65%+ observed rate about 5% of the time -
# which is exactly the trap: the flattering run is the one you believe.
MIN_TRADES_FOR_A_RATE = 30

# A strategy needs to survive its own worst stretch, not its average one.
ALARMING_DRAWDOWN_PCT = 20.0


@dataclass(frozen=True, slots=True)
class BacktestReport:
    trades: int
    wins: int
    losses: int
    gross_profit: Decimal
    gross_loss: Decimal
    net_pnl: Decimal
    starting_balance: Decimal
    ending_balance: Decimal
    max_drawdown: Decimal
    max_drawdown_pct: float
    longest_losing_streak: int
    largest_loss: Decimal
    largest_win: Decimal
    bars_replayed: int
    median_slippage_bps: float

    # ── the honest qualifiers ───────────────────────────────────────────────
    @property
    def sample_is_meaningful(self) -> bool:
        return self.trades >= MIN_TRADES_FOR_A_RATE

    @property
    def win_rate(self) -> float | None:
        """None below the sample floor, deliberately.

        Returning 0.67 for 3 trades invites someone to read it as 67%. None
        forces the caller to say "not enough trades" instead.
        """
        if not self.sample_is_meaningful or self.trades == 0:
            return None
        return self.wins / self.trades

    @property
    def expectancy(self) -> Decimal | None:
        """Average PnL per trade. The number that actually compounds."""
        if self.trades == 0:
            return None
        return self.net_pnl / Decimal(self.trades)

    @property
    def profit_factor(self) -> float | None:
        """Gross profit / gross loss. None when nothing was lost - a strategy
        that has never lost has not been tested, and an infinite profit factor
        would be reported as excellent."""
        if self.gross_loss == 0:
            return None
        return float(self.gross_profit / abs(self.gross_loss))

    @property
    def survivable(self) -> bool:
        """Would this have kept the account alive? Separate from profitable,
        because they are different questions and only one of them ends the
        experiment."""
        return self.max_drawdown_pct < ALARMING_DRAWDOWN_PCT

    def caveats(self) -> list[str]:
        """Everything a reader must know before believing the numbers above.

        Returned as data rather than printed, so a caller cannot render the
        metrics without also having been handed the reasons not to trust them.
        """
        out: list[str] = []
        if self.trades == 0:
            out.append("NO TRADES. This measured nothing - check the mandate and the edge floor.")
            return out
        if not self.sample_is_meaningful:
            out.append(
                f"{self.trades} trades is not a sample. Win rate is withheld below "
                f"{MIN_TRADES_FOR_A_RATE}; treat everything here as anecdote."
            )
        if not self.survivable:
            out.append(
                f"Max drawdown {self.max_drawdown_pct:.1f}% would likely have ended the "
                f"experiment before the edge showed up."
            )
        if self.longest_losing_streak >= 8:
            out.append(
                f"Longest losing streak {self.longest_losing_streak}. The question is not "
                f"whether the maths survives it, it is whether the operator does."
            )
        if self.gross_loss == 0:
            out.append("Nothing ever lost. That is a sign of too little data, not of quality.")
        out.append("Not annualised. These are the results of THIS window, nothing more.")
        return out

    def render(self) -> str:
        lines = [
            "",
            "Backtest",
            "────────────────────────────────────────",
            f"  bars replayed        {self.bars_replayed:>12,}",
            f"  trades               {self.trades:>12,}",
            f"  wins / losses        {self.wins:>6,} / {self.losses:<5,}",
        ]
        rate = self.win_rate
        lines.append(
            f"  win rate             {f'{rate:.1%}' if rate is not None else 'withheld':>12}"
        )
        exp = self.expectancy
        lines += [
            f"  expectancy/trade     {f'{exp:.2f}' if exp is not None else 'n/a':>12}",
            f"  net pnl              {self.net_pnl:>12.2f}",
            f"  balance              {self.starting_balance:.0f} -> {self.ending_balance:.2f}",
        ]
        pf = self.profit_factor
        lines += [
            f"  profit factor        {f'{pf:.2f}' if pf is not None else 'n/a':>12}",
            f"  max drawdown         {self.max_drawdown:>9.2f} ({self.max_drawdown_pct:.1f}%)",
            f"  longest losing run   {self.longest_losing_streak:>12}",
            f"  largest win / loss   {self.largest_win:.2f} / {self.largest_loss:.2f}",
            f"  median slippage      {self.median_slippage_bps:>9.2f} bps",
            "────────────────────────────────────────",
        ]
        for caveat in self.caveats():
            lines.append(f"  ! {caveat}")
        lines.append("")
        return "\n".join(lines)


def analyse(
    trades: list[ClosedTrade],
    *,
    starting_balance: Decimal,
    bars_replayed: int,
    slippage_samples: list[float],
) -> BacktestReport:
    """Reduce a trade list to the report. Pure arithmetic, no I/O."""
    wins = [t for t in trades if t.won]
    losses = [t for t in trades if not t.won]

    gross_profit = sum((t.pnl for t in wins), Decimal(0))
    gross_loss = sum((t.pnl for t in losses), Decimal(0))
    net = gross_profit + gross_loss

    # Drawdown from the running PEAK, not from the start. Measuring from the
    # start hides the case that matters: up 40%, then down 30% from there, is a
    # 30% drawdown even though the account is still ahead - and it is the drop
    # from the high-water mark that makes people stop.
    peak = starting_balance
    max_dd = Decimal(0)
    balance = starting_balance
    for t in trades:
        balance = t.balance_after
        peak = max(peak, balance)
        max_dd = max(max_dd, peak - balance)

    dd_pct = float(max_dd / peak * 100) if peak > 0 else 0.0

    streak = worst_streak = 0
    for t in trades:
        streak = 0 if t.won else streak + 1
        worst_streak = max(worst_streak, streak)

    return BacktestReport(
        trades=len(trades),
        wins=len(wins),
        losses=len(losses),
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        net_pnl=net,
        starting_balance=starting_balance,
        ending_balance=balance,
        max_drawdown=max_dd,
        max_drawdown_pct=dd_pct,
        longest_losing_streak=worst_streak,
        largest_loss=min((t.pnl for t in trades), default=Decimal(0)),
        largest_win=max((t.pnl for t in trades), default=Decimal(0)),
        bars_replayed=bars_replayed,
        median_slippage_bps=(statistics.median(slippage_samples) if slippage_samples else 0.0),
    )
