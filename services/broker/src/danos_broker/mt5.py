"""MT5Bridge: BrokerAdapter over RPyC to a Wine container.

    DanOS (Linux)                    mt5-bridge container
    ┌──────────────┐   RPyC 18812   ┌────────────────────────┐
    │  MT5Bridge   │ ─────────────► │ Wine + Python (Windows)│
    │  (this file) │ ◄───────────── │   MetaTrader5 module   │
    └──────────────┘                │   MT5 terminal (GUI)   │
                                    └────────────────────────┘
                                           ONE ACCOUNT ONLY

THIS IS THE RISKIEST INTEGRATION IN THE SYSTEM. A Windows GUI application under
Wine, driven over a socket, with no published production track record and three
competing community forks. It gets a 10-day proving window; if it does not hold,
FX and metals route through IBKR and this file is deleted rather than nursed.

Everything upstream speaks BrokerAdapter, so that pivot costs an implementation,
not a rewrite. This file names MT5; nothing above it does.

DESIGN FOR THE FAILURE MODES THAT ACTUALLY HAPPEN:

  - AUTOTRADING DISABLED is the classic silent killer. The terminal accepts the
    connection, reports a healthy account, and rejects every single order with
    retcode 10027. Without an explicit check you lose a day to it.
  - The terminal can be re-logged out from under you, which is why every send
    goes through AccountBoundBroker.
  - RPyC connections die quietly. Staleness is tracked and surfaces as a
    demotion trigger rather than as a hang.

⚠️  NOT YET RUN AGAINST A LIVE TERMINAL. The MetaTrader5 API is well documented
and stable, so this is written with more confidence than the Kronos adapter, but
"documented" is not "verified". The 10-day clock starts when this first
authenticates against the real IC Markets demo, not now.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from danos_contracts import ExecutionMode, Side
from danos_contracts.events import Fill, OrderValidated

from danos_broker.adapter import (
    AccountInfo,
    BrokerError,
    BrokerUnavailableError,
    Position,
    slippage_bps,
)

log = logging.getLogger("danos.broker.mt5")

# Identifies orders this system placed, so a human trading the same account by
# hand stays distinguishable in the history.
MAGIC = 20260731

TRADE_RETCODE_DONE = 10009

# The ones worth naming. A bare "order failed, retcode 10027" costs an afternoon.
RETCODE_MEANINGS: dict[int, str] = {
    10004: "REQUOTE - price moved; widen deviation or retry",
    10006: "REJECTED by the dealer",
    10013: "INVALID REQUEST - malformed order",
    10014: "INVALID VOLUME - below min lot, above max, or wrong step",
    10015: "INVALID PRICE",
    10016: "INVALID STOPS - stop/target too close to price (check stops level)",
    10018: "MARKET CLOSED",
    10019: "NO MONEY - insufficient free margin",
    10027: (
        "AUTOTRADING DISABLED IN THE TERMINAL. The connection is healthy and the "
        "account reports fine, but every order will be rejected. Enable the "
        "AutoTrading button in MT5, or set it in the terminal's Expert Advisors "
        "options. THIS IS THE MOST COMMON CAUSE OF 'nothing trades and nothing "
        "looks broken'."
    ),
    10030: "UNSUPPORTED FILLING MODE - try IOC instead of FOK for this symbol",
}


class Mt5Namespace(Protocol):
    """The subset of the MetaTrader5 module this adapter uses.

    Declared as a Protocol so tests inject a fake and the whole adapter is
    exercised with no Wine, no terminal and no RPyC anywhere.
    """

    def initialize(self, **kwargs: Any) -> bool: ...  # pragma: no cover
    def login(self, login: int, password: str, server: str) -> bool: ...  # pragma: no cover
    def shutdown(self) -> None: ...  # pragma: no cover
    def last_error(self) -> tuple[int, str]: ...  # pragma: no cover
    def account_info(self) -> Any: ...  # pragma: no cover
    def positions_get(self, **kwargs: Any) -> Any: ...  # pragma: no cover
    def symbol_info_tick(self, symbol: str) -> Any: ...  # pragma: no cover
    def symbol_info(self, symbol: str) -> Any: ...  # pragma: no cover
    def order_send(self, request: dict[str, Any]) -> Any: ...  # pragma: no cover
    def terminal_info(self) -> Any: ...  # pragma: no cover


@dataclass(frozen=True, slots=True)
class Mt5Credentials:
    login: str
    password: str
    server: str

    def __post_init__(self) -> None:
        if not (self.login and self.password and self.server):
            msg = "MT5 needs login, password AND server - an incomplete set cannot connect"
            raise ValueError(msg)


class Mt5Bridge:
    """One bridge, ONE account. Never shared, never re-pointed."""

    name = "mt5"

    def __init__(
        self,
        credentials: Mt5Credentials,
        *,
        namespace: Mt5Namespace | None = None,
        deviation_points: int = 20,
        staleness_seconds: float = 120.0,
    ) -> None:
        self._creds = credentials
        self.expected_login = credentials.login
        self._mt5 = namespace
        self._deviation = deviation_points
        self._staleness_seconds = staleness_seconds
        self._last_ok: float | None = None
        self._connected = False

    # ── connection ──────────────────────────────────────────────────────────
    def _ns(self) -> Mt5Namespace:
        if self._mt5 is None:
            msg = (
                "no MetaTrader5 namespace. In production this is the RPyC proxy from "
                "the mt5-bridge container; in tests, inject a fake."
            )
            raise BrokerUnavailableError(msg)
        return self._mt5

    async def connect(self) -> None:
        ns = self._ns()
        if not ns.initialize():
            code, text = ns.last_error()
            msg = f"MT5 initialize() failed: {code} {text}"
            raise BrokerUnavailableError(msg)

        if not ns.login(int(self._creds.login), self._creds.password, self._creds.server):
            code, text = ns.last_error()
            ns.shutdown()
            msg = (
                f"MT5 login failed for account {self._creds.login} on "
                f"{self._creds.server}: {code} {text}"
            )
            raise BrokerUnavailableError(msg)

        self._connected = True
        self._touch()

        # Check this AT STARTUP, not at the first rejected order. The terminal
        # will happily report a healthy account while refusing every trade.
        if not await self.autotrading_enabled():
            msg = RETCODE_MEANINGS[10027]
            raise BrokerError(msg)

        log.info("MT5 bridge connected: account %s on %s", self._creds.login, self._creds.server)

    async def close(self) -> None:
        if self._connected and self._mt5 is not None:
            self._mt5.shutdown()
        self._connected = False

    def _touch(self) -> None:
        self._last_ok = time.monotonic()

    @property
    def seconds_since_last_success(self) -> float:
        """Feeds the BRIDGE_STALENESS demotion trigger.

        RPyC connections die quietly. Without this the desk would sit waiting
        for a terminal that stopped answering an hour ago.
        """
        return float("inf") if self._last_ok is None else time.monotonic() - self._last_ok

    @property
    def is_stale(self) -> bool:
        return self.seconds_since_last_success > self._staleness_seconds

    async def autotrading_enabled(self) -> bool:
        info = self._ns().terminal_info()
        if info is None:
            return False
        return bool(getattr(info, "trade_allowed", False))

    async def healthy(self) -> bool:
        if not self._connected:
            return False
        try:
            info = self._ns().account_info()
        except Exception:  # noqa: BLE001 - health checks never raise
            log.exception("MT5 health check failed")
            return False
        if info is None:
            return False
        self._touch()
        return not self.is_stale

    # ── reads ───────────────────────────────────────────────────────────────
    async def account(self) -> AccountInfo:
        info = self._ns().account_info()
        if info is None:
            code, text = self._ns().last_error()
            msg = f"account_info() returned nothing: {code} {text}"
            raise BrokerUnavailableError(msg)
        self._touch()
        return AccountInfo(
            login=str(info.login),
            server=str(getattr(info, "server", self._creds.server)),
            currency=str(getattr(info, "currency", "USD")),
            balance=Decimal(str(info.balance)),
            equity=Decimal(str(info.equity)),
            margin_used=Decimal(str(getattr(info, "margin", 0))),
            margin_free=Decimal(str(getattr(info, "margin_free", 0))),
        )

    async def positions(self) -> list[Position]:
        raw = self._ns().positions_get()
        self._touch()
        if raw is None:
            return []
        out: list[Position] = []
        for p in raw:
            # MT5 position type: 0 = BUY, 1 = SELL.
            side = Side.BUY if int(p.type) == 0 else Side.SELL
            out.append(
                Position(
                    ticket=str(p.ticket),
                    symbol=str(p.symbol),
                    side=side,
                    volume=Decimal(str(p.volume)),
                    open_price=Decimal(str(p.price_open)),
                    stop_loss=Decimal(str(p.sl)) if getattr(p, "sl", 0) else None,
                    take_profit=Decimal(str(p.tp)) if getattr(p, "tp", 0) else None,
                    opened_at=datetime.fromtimestamp(int(p.time), tz=UTC),
                    unrealised=Decimal(str(getattr(p, "profit", 0))),
                )
            )
        return out

    # ── writes ──────────────────────────────────────────────────────────────
    async def place(self, order: OrderValidated) -> Fill:
        """Send a market order.

        NOTE: this is reached only through AccountBoundBroker, which has already
        re-verified the terminal's account. This method does NOT re-check - one
        guard, in one place, rather than a second half-implementation here.
        """
        ns = self._ns()
        intent = order.intent

        tick = ns.symbol_info_tick(intent.symbol)
        if tick is None:
            msg = f"no tick for {intent.symbol}; is the symbol in Market Watch?"
            raise BrokerError(msg)

        is_buy = intent.side is Side.BUY
        price = float(tick.ask if is_buy else tick.bid)

        request = {
            "action": 1,  # TRADE_ACTION_DEAL
            "symbol": intent.symbol,
            "volume": float(intent.volume),
            "type": 0 if is_buy else 1,  # ORDER_TYPE_BUY / SELL
            "price": price,
            "sl": float(intent.stop_loss),
            "tp": float(intent.take_profit) if intent.take_profit else 0.0,
            "deviation": self._deviation,
            "magic": MAGIC,
            "comment": f"danos:{intent.strategy}"[:31],  # MT5 truncates at 31 chars
            "type_time": 0,  # ORDER_TIME_GTC
            "type_filling": 1,  # ORDER_FILLING_IOC - broader venue support than FOK
        }

        result = ns.order_send(request)
        if result is None:
            code, text = ns.last_error()
            msg = f"order_send returned nothing: {code} {text}"
            raise BrokerError(msg)

        retcode = int(result.retcode)
        if retcode != TRADE_RETCODE_DONE:
            meaning = RETCODE_MEANINGS.get(retcode, "unmapped retcode")
            msg = f"order rejected for {intent.symbol}: retcode {retcode} - {meaning}"
            raise BrokerError(msg)

        self._touch()
        fill_price = Decimal(str(result.price))
        info = await self.account()

        return Fill(
            symbol=intent.symbol,
            side=intent.side,
            volume=Decimal(str(result.volume)),
            fill_price=fill_price,
            expected_price=Decimal(str(price)),
            slippage_bps=slippage_bps(
                expected=Decimal(str(price)), filled=fill_price, side=intent.side
            ),
            broker_order_id=str(result.order),
            broker=f"mt5:{self._creds.server}",
            # From the NORMALIZED account info, never raw venue output: MT5
            # returns login as an int and Fill.account_login is a str.
            account_login=info.login,
            fee=Decimal(0),  # MT5 books commission separately, reconciled later
            mode=intent.mode,
            filled_at=datetime.now(UTC),
        )

    async def flatten_all(self) -> list[Fill]:
        """Close every open position. Best effort, and it REPORTS what it could
        not close rather than claiming success."""
        ns = self._ns()
        fills: list[Fill] = []
        failures: list[str] = []

        for pos in await self.positions():
            tick = ns.symbol_info_tick(pos.symbol)
            if tick is None:
                failures.append(f"{pos.symbol}: no tick")
                continue

            closing_buy = pos.side is Side.SELL
            price = float(tick.ask if closing_buy else tick.bid)
            result = ns.order_send(
                {
                    "action": 1,
                    "symbol": pos.symbol,
                    "volume": float(pos.volume),
                    "type": 0 if closing_buy else 1,
                    "position": int(pos.ticket),
                    "price": price,
                    "deviation": self._deviation,
                    "magic": MAGIC,
                    "comment": "danos:flatten",
                    "type_time": 0,
                    "type_filling": 1,
                }
            )
            if result is None or int(result.retcode) != TRADE_RETCODE_DONE:
                code = "none" if result is None else int(result.retcode)
                failures.append(f"{pos.symbol} ticket {pos.ticket}: retcode {code}")
                continue

            fills.append(
                Fill(
                    symbol=pos.symbol,
                    side=Side.BUY if closing_buy else Side.SELL,
                    volume=pos.volume,
                    fill_price=Decimal(str(result.price)),
                    expected_price=Decimal(str(price)),
                    slippage_bps=0.0,
                    broker_order_id=str(result.order),
                    broker=f"mt5:{self._creds.server}",
                    account_login=self.expected_login,
                    fee=Decimal(0),
                    mode=ExecutionMode.LIVE,
                    filled_at=datetime.now(UTC),
                )
            )

        if failures:
            # A kill switch that silently half-worked is worse than one that
            # failed loudly: the operator believes they are flat and are not.
            msg = f"flatten_all could not close {len(failures)} position(s): {'; '.join(failures)}"
            raise BrokerError(msg)
        return fills
