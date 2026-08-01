"""The backtest harness and its metrics.

Two things under test:

  1. The harness cannot see the future. Asserted directly against the window,
     because look-ahead bias does not make a backtest fail - it makes it
     BETTER, which is why it survives so long.

  2. The metrics cannot flatter. A 70% win rate with one ruinous loss must not
     read as success, and a three-trade sample must not report a percentage.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_broker.replay import ClosedTrade
from danos_contracts import Side
from danos_data.providers import Candle
from danos_runner import BacktestConfig, BacktestError, WindowedProvider, analyse
from danos_runner.metrics import MIN_TRADES_FOR_A_RATE

T0 = datetime(2026, 7, 1, tzinfo=UTC)


def tape(n: int = 100) -> list[Candle]:
    px, d = Decimal("3350"), Decimal("0.5")
    return [
        Candle(
            ts=T0 + timedelta(minutes=5 * i),
            open=px + d * i,
            high=px + d * i + 3,
            low=px + d * i - 3,
            close=px + d * i,
            volume=Decimal(100),
        )
        for i in range(n)
    ]


def trade(pnl: str, *, balance_after: str, won: bool | None = None) -> ClosedTrade:
    p = Decimal(pnl)
    return ClosedTrade(
        symbol="XAUUSD",
        side=Side.BUY,
        volume=Decimal("0.1"),
        open_price=Decimal(3350),
        close_price=Decimal(3350) + p,
        pnl=p,
        reason="target" if p > 0 else "stop",
        balance_after=Decimal(balance_after),
    )


class TestTheWindowCannotSeeTheFuture:
    """Look-ahead bias does not make a backtest fail. It makes it better, and
    that is precisely why it goes unnoticed."""

    async def test_only_bars_up_to_the_cursor_are_served(self) -> None:
        bars = tape(100)
        provider = WindowedProvider({"XAUUSD": bars}, warmup=50)

        served = await provider.fetch_bars("XAUUSD", "5m", 1000)
        assert len(served) == 50
        assert served[-1].ts == bars[49].ts, "the newest visible bar is bar 49, not 50"

    async def test_the_bar_at_the_cursor_is_withheld(self) -> None:
        """Off by one here is the whole bug: `[:cursor + 1]` would hand the
        decision the bar it is about to be judged on."""
        bars = tape(100)
        provider = WindowedProvider({"XAUUSD": bars}, warmup=50)
        served = await provider.fetch_bars("XAUUSD", "5m", 1000)
        assert bars[50] not in served

    async def test_advancing_reveals_exactly_one_more_bar(self) -> None:
        bars = tape(100)
        provider = WindowedProvider({"XAUUSD": bars}, warmup=50)
        provider.advance(1)
        served = await provider.fetch_bars("XAUUSD", "5m", 1000)
        assert len(served) == 51
        assert served[-1].ts == bars[50].ts

    async def test_the_limit_still_applies(self) -> None:
        provider = WindowedProvider({"XAUUSD": tape(100)}, warmup=80)
        assert len(await provider.fetch_bars("XAUUSD", "5m", 10)) == 10

    def test_an_empty_tape_is_refused(self) -> None:
        with pytest.raises(BacktestError, match="nothing to replay"):
            WindowedProvider({}, warmup=10)

    def test_exhaustion_is_reported(self) -> None:
        provider = WindowedProvider({"XAUUSD": tape(60)}, warmup=50)
        assert not provider.exhausted()
        provider.advance(20)
        assert provider.exhausted()


class TestConfigValidation:
    def test_a_tiny_warmup_is_refused(self) -> None:
        """A decision made on 20 bars when production gives it 500 is a
        different decision, and the backtest would measure the warm-up."""
        with pytest.raises(ValueError, match="warmup_bars"):
            BacktestConfig(warmup_bars=1)

    def test_a_zero_step_is_refused(self) -> None:
        with pytest.raises(ValueError, match="step_bars"):
            BacktestConfig(step_bars=0)


class TestMetricsRefuseToFlatter:
    def _report(self, trades: list[ClosedTrade], start: str = "10000"):  # type: ignore[no-untyped-def]
        return analyse(
            trades,
            starting_balance=Decimal(start),
            bars_replayed=1000,
            slippage_samples=[1.0, 2.0, 3.0],
        )

    def test_a_small_sample_withholds_the_win_rate(self) -> None:
        """Returning 0.67 for 3 trades invites it to be read as 67%."""
        r = self._report(
            [
                trade("100", balance_after="10100"),
                trade("100", balance_after="10200"),
                trade("-50", balance_after="10150"),
            ]
        )
        assert r.win_rate is None
        assert not r.sample_is_meaningful
        assert any("not a sample" in c for c in r.caveats())

    def test_a_large_enough_sample_reports_it(self) -> None:
        trades = []
        bal = Decimal(10_000)
        for i in range(MIN_TRADES_FOR_A_RATE):
            pnl = Decimal(100) if i % 2 == 0 else Decimal(-50)
            bal += pnl
            trades.append(trade(str(pnl), balance_after=str(bal)))
        r = self._report(trades)
        assert r.win_rate is not None
        assert r.sample_is_meaningful

    def test_a_high_win_rate_with_one_ruinous_loss_is_not_survivable(self) -> None:
        """THE case this module exists for. Win rate says 'excellent'.
        Drawdown says the account is gone."""
        trades = []
        bal = Decimal(10_000)
        for _ in range(35):
            bal += Decimal(100)
            trades.append(trade("100", balance_after=str(bal)))
        bal -= Decimal(6000)
        trades.append(trade("-6000", balance_after=str(bal)))

        r = self._report(trades)
        assert r.win_rate is not None and r.win_rate > 0.9, "win rate looks superb"
        assert not r.survivable, "and the drawdown says otherwise"
        assert any("drawdown" in c.lower() for c in r.caveats())

    def test_drawdown_is_measured_from_the_running_peak(self) -> None:
        """Up 40% then down 30% from there IS a 30% drawdown, even though the
        account is still ahead. Measuring from the start would hide it."""
        r = self._report(
            [
                trade("4000", balance_after="14000"),
                trade("-4200", balance_after="9800"),
            ]
        )
        assert r.max_drawdown == Decimal(4200)
        assert r.max_drawdown_pct == pytest.approx(30.0, abs=0.1)

    def test_the_longest_losing_streak_is_tracked(self) -> None:
        bal = Decimal(10_000)
        trades = []
        for pnl in ("100", "-50", "-50", "-50", "-50", "100", "-50"):
            bal += Decimal(pnl)
            trades.append(trade(pnl, balance_after=str(bal)))
        assert self._report(trades).longest_losing_streak == 4

    def test_never_having_lost_is_a_warning_not_a_boast(self) -> None:
        r = self._report([trade("100", balance_after="10100")])
        assert r.profit_factor is None, "an infinite profit factor would read as excellent"
        assert any("too little data" in c for c in r.caveats())

    def test_zero_trades_says_it_measured_nothing(self) -> None:
        r = self._report([])
        assert r.trades == 0
        assert r.expectancy is None
        assert any("NO TRADES" in c for c in r.caveats())

    def test_every_report_says_it_is_not_annualised(self) -> None:
        """Annualising a two-week backtest is arithmetically defensible and
        completely fictional."""
        r = self._report([trade("100", balance_after="10100")])
        assert any("annualis" in c.lower() for c in r.caveats())

    def test_expectancy_is_per_trade_not_total(self) -> None:
        r = self._report(
            [
                trade("100", balance_after="10100"),
                trade("-50", balance_after="10050"),
            ]
        )
        assert r.expectancy == Decimal(25)

    def test_render_never_prints_a_withheld_rate_as_a_number(self) -> None:
        text = self._report([trade("100", balance_after="10100")]).render()
        assert "withheld" in text
        assert "100.0%" not in text
