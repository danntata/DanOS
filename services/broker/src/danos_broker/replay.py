"""ReplayBroker: the forward-test harness.

WHY THIS IS THE MOST IMPORTANT FILE IN M2.

Stripping crypto removed the only 24/7 venue, so forward-testing now runs at
24/5 with two dead days a week. The demo->micro-live gate wants 200 trades over
30 days; at 3-10 debates a day on FX hours that is most of a year. Meanwhile the
one path to a real order is a Windows GUI app under Wine with no published
production track record.

Replay decouples those two problems. It replays recorded tape at whatever speed
the CPU allows, so a month of system behaviour takes an hour and the promotion
gate becomes reachable regardless of whether the MT5 bridge ever holds.

It also gives the SLK claims something to be measured against. The source asserts
70-80% win rates, ~90% wick rotation, ~70% open-close return, with no sample
behind any of them. Replay is where those stop being hypotheses.

    recorded bars ──► same DataService, same forecast, same L3, same mode machine
                             │
                             └──► ReplayBroker fills against the NEXT bar
                                  with modelled spread and slippage

WHAT IT DELIBERATELY DOES NOT MODEL: order-book depth, partial fills, requotes,
weekend gaps beyond what the tape contains, or broker-side stop hunting. A
replay result is an UPPER BOUND on live performance, never a prediction of it.
That is stated here because a harness that flatters itself is worse than none.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from danos_contracts import ExecutionMode, Side
from danos_contracts.events import Fill, OrderValidated
from danos_data.providers import Candle

from danos_broker.adapter import (
    AccountInfo,
    BrokerError,
    Position,
    slippage_bps,
)

log = logging.getLogger("danos.broker.replay")


@dataclass(frozen=True, slots=True)
class ReplayCosts:
    """Execution costs, per instrument. Supplied, never guessed.

    Real IC Markets spreads differ by instrument, session and volatility. Baking
    in a single number would make every replay result quietly wrong in a
    direction that flatters the strategy.
    """

    spread_points: Decimal
    commission_per_lot: Decimal = Decimal(0)
    slippage_points: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        if self.spread_points < 0 or self.slippage_points < 0:
            msg = "costs cannot be negative"
            raise ValueError(msg)


@dataclass
class _OpenPosition:
    ticket: str
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal | None
    opened_at: datetime


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """One round trip. Recorded individually because the numbers that decide
    whether a strategy is survivable - max drawdown, expectancy, the longest
    losing streak - cannot be reconstructed from aggregates.

    A strategy with a 70% win rate and one catastrophic loss is a losing
    strategy, and a summary that only reports win rate says it is a good one.
    """

    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    close_price: Decimal
    pnl: Decimal
    reason: str
    balance_after: Decimal

    @property
    def won(self) -> bool:
        return self.pnl > 0


@dataclass
class ReplayStats:
    """What the harness is actually for: counting, not narrating."""

    orders_placed: int = 0
    stops_hit: int = 0
    targets_hit: int = 0
    bars_replayed: int = 0
    realised_pnl: Decimal = Decimal(0)
    slippage_samples: list[float] = field(default_factory=list)
    trades: list[ClosedTrade] = field(default_factory=list)

    @property
    def median_slippage_bps(self) -> float:
        if not self.slippage_samples:
            return 0.0
        s = sorted(self.slippage_samples)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


class ReplayBroker:
    """Fills against the NEXT bar, never the current one.

    Filling on the bar that produced the signal is look-ahead bias, and it is
    the single easiest way to build a backtest that looks superb and loses money.
    The current bar's close is what the decision saw; the next bar's open is the
    earliest price the order could actually have touched.
    """

    name = "replay"

    def __init__(
        self,
        *,
        expected_login: str = "REPLAY",
        starting_balance: Decimal = Decimal(10_000),
        costs: dict[str, ReplayCosts] | None = None,
        default_costs: ReplayCosts | None = None,
    ) -> None:
        self.expected_login = expected_login
        self._balance = starting_balance
        self._starting = starting_balance
        self._costs = costs or {}
        self._default_costs = default_costs
        self._positions: dict[str, _OpenPosition] = {}
        self._ticket_seq = 0
        self._tape: dict[str, list[Candle]] = {}
        self._cursor: dict[str, int] = {}
        self.stats = ReplayStats()
        self.connected = False

    # ── tape ────────────────────────────────────────────────────────────────
    def load_tape(self, symbol: str, candles: list[Candle]) -> None:
        if len(candles) < 2:
            msg = f"{symbol}: replay needs at least 2 bars (fills land on the NEXT one)"
            raise ValueError(msg)
        self._tape[symbol] = sorted(candles, key=lambda c: c.ts)
        self._cursor[symbol] = 0

    def _costs_for(self, symbol: str) -> ReplayCosts:
        c = self._costs.get(symbol, self._default_costs)
        if c is None:
            msg = (
                f"no execution costs configured for {symbol}. Supply ReplayCosts "
                f"per instrument - a guessed spread makes every result quietly "
                f"wrong in the strategy's favour."
            )
            raise BrokerError(msg)
        return c

    def _next_bar(self, symbol: str) -> Candle | None:
        idx = self._cursor.get(symbol, 0)
        tape = self._tape.get(symbol, [])
        return tape[idx + 1] if idx + 1 < len(tape) else None

    def close_position(self, ticket: str, price: Decimal | None = None) -> None:
        """Close a position at the current bar, or at an explicit price.

        Public because a harness legitimately needs to flatten - end of tape,
        end of session, a test proving the desk notices a freed slot. Routed
        through the same `_close` as a stop or target so the trade is recorded
        identically; a separate path would produce trades the metrics never saw.
        """
        pos = self._positions.get(ticket)
        if pos is None:
            msg = f"no open position {ticket}"
            raise BrokerError(msg)
        at = price if price is not None else self._current_price(pos.symbol)
        self._close(ticket, at, "manual")

    def _current_price(self, symbol: str) -> Decimal:
        bars = self._tape.get(symbol, [])
        idx = min(self._cursor.get(symbol, 0), len(bars) - 1)
        if idx < 0 or not bars:
            msg = f"{symbol}: no tape to price against"
            raise BrokerError(msg)
        return bars[idx].close

    def symbols(self) -> list[str]:
        """Which symbols have a tape loaded. The backtest harness advances each
        of them in lockstep with its own window."""
        return list(self._tape)

    def advance(self, symbol: str) -> Candle | None:
        """Step one bar and settle anything the new bar touched."""
        idx = self._cursor.get(symbol, 0)
        tape = self._tape.get(symbol, [])
        if idx + 1 >= len(tape):
            return None
        self._cursor[symbol] = idx + 1
        bar = tape[idx + 1]
        self.stats.bars_replayed += 1
        self._settle(symbol, bar)
        return bar

    # ── settlement ──────────────────────────────────────────────────────────
    def _settle(self, symbol: str, bar: Candle) -> None:
        """Resolve stops and targets against the bar's RANGE.

        When a bar's range contains both the stop and the target, the STOP is
        assumed hit. Intrabar order is unknowable from OHLC, and assuming the
        favourable one is how backtests manufacture edge that does not exist.
        """
        for ticket, pos in list(self._positions.items()):
            if pos.symbol != symbol:
                continue

            hit_stop = (
                bar.low <= pos.stop_loss if pos.side is Side.BUY else bar.high >= pos.stop_loss
            )
            hit_target = pos.take_profit is not None and (
                bar.high >= pos.take_profit if pos.side is Side.BUY else bar.low <= pos.take_profit
            )

            if hit_stop:
                self._close(ticket, pos.stop_loss, "stop")
            elif hit_target and pos.take_profit is not None:
                self._close(ticket, pos.take_profit, "target")

    def _close(self, ticket: str, price: Decimal, reason: str) -> None:
        pos = self._positions.pop(ticket)
        direction = Decimal(1) if pos.side is Side.BUY else Decimal(-1)
        pnl = (price - pos.open_price) * direction * pos.volume
        self._balance += pnl
        self.stats.realised_pnl += pnl
        if reason == "stop":
            self.stats.stops_hit += 1
        else:
            self.stats.targets_hit += 1
        self.stats.trades.append(
            ClosedTrade(
                symbol=pos.symbol,
                side=pos.side,
                volume=pos.volume,
                open_price=pos.open_price,
                close_price=price,
                pnl=pnl,
                reason=reason,
                balance_after=self._balance,
            )
        )
        log.debug("replay close %s %s @ %s pnl=%s", ticket, reason, price, pnl)

    # ── BrokerAdapter ───────────────────────────────────────────────────────
    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def healthy(self) -> bool:
        return self.connected

    async def account(self) -> AccountInfo:
        return AccountInfo(
            login=self.expected_login,
            server="replay",
            currency="USD",
            balance=self._balance,
            equity=self._balance,
            margin_used=Decimal(0),
            margin_free=self._balance,
        )

    async def positions(self) -> list[Position]:
        return [
            Position(
                ticket=p.ticket,
                symbol=p.symbol,
                side=p.side,
                volume=p.volume,
                open_price=p.open_price,
                stop_loss=p.stop_loss,
                take_profit=p.take_profit,
                opened_at=p.opened_at,
                unrealised=Decimal(0),
            )
            for p in self._positions.values()
        ]

    async def place(self, order: OrderValidated) -> Fill:
        intent = order.intent
        nxt = self._next_bar(intent.symbol)
        if nxt is None:
            msg = f"{intent.symbol}: tape exhausted, cannot fill"
            raise BrokerError(msg)

        costs = self._costs_for(intent.symbol)

        # Fill at the NEXT bar's open, worsened by half-spread plus slippage.
        # Cost always works against you: that is what a cost is.
        adverse = (costs.spread_points / 2) + costs.slippage_points
        fill_price = nxt.open + adverse if intent.side is Side.BUY else nxt.open - adverse

        self._ticket_seq += 1
        ticket = f"replay-{self._ticket_seq:06d}"
        self._positions[ticket] = _OpenPosition(
            ticket=ticket,
            symbol=intent.symbol,
            side=intent.side,
            volume=intent.volume,
            open_price=fill_price,
            stop_loss=intent.stop_loss,
            take_profit=intent.take_profit,
            opened_at=nxt.ts,
        )

        commission = costs.commission_per_lot * intent.volume
        self._balance -= commission
        self.stats.orders_placed += 1

        slip = slippage_bps(expected=nxt.open, filled=fill_price, side=intent.side)
        self.stats.slippage_samples.append(slip)

        return Fill(
            symbol=intent.symbol,
            side=intent.side,
            volume=intent.volume,
            fill_price=fill_price,
            expected_price=nxt.open,
            slippage_bps=slip,
            broker_order_id=ticket,
            broker="replay",
            account_login=self.expected_login,
            fee=commission,
            mode=ExecutionMode.PAPER,
            filled_at=nxt.ts,
        )

    async def flatten_all(self) -> list[Fill]:
        fills: list[Fill] = []
        for ticket, pos in list(self._positions.items()):
            tape = self._tape.get(pos.symbol, [])
            idx = self._cursor.get(pos.symbol, 0)
            price = tape[idx].close if idx < len(tape) else pos.open_price
            self._close(ticket, price, "flatten")
            fills.append(
                Fill(
                    symbol=pos.symbol,
                    side=Side.SELL if pos.side is Side.BUY else Side.BUY,
                    volume=pos.volume,
                    fill_price=price,
                    expected_price=price,
                    slippage_bps=0.0,
                    broker_order_id=f"{ticket}-flat",
                    broker="replay",
                    account_login=self.expected_login,
                    fee=Decimal(0),
                    mode=ExecutionMode.PAPER,
                    filled_at=datetime.now(UTC),
                )
            )
        return fills
