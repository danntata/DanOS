"""Shared test doubles.

FakeMt5 lived inside test_mt5.py, which meant the bridge-server tests could
not use it without importing one test module from another. Moving it here
keeps ONE fake MetaTrader in the tree: two would drift, and the drift would be
invisible because each suite would keep passing against its own copy.
"""

from __future__ import annotations

from typing import Any


class FakeObj:
    """A bag of attributes, standing in for MetaTrader's named tuples."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class FakeMt5:
    """Stands in for the MetaTrader5 module. Every knob a test needs."""

    def __init__(self, *, login: int = 52983217) -> None:
        self.account_login = login
        self.initialized = False
        self.logged_in = False
        self.trade_allowed = True
        self.tick_available = True
        self.next_retcode = 10009
        self.sent: list[dict[str, Any]] = []
        self.open_positions: list[Any] = []
        self.shutdown_calls = 0
        self.init_ok = True
        self.login_ok = True
        # The bridge-server suite asserts on the CALL COUNT rather than the
        # response, because an identical response is exactly what a double-send
        # would also produce.
        self.order_send_calls = 0
        # /health reports `connected` separately from `logged_in`, because they
        # are different facts and only one of them is about having an account.
        self.connected = True
        self.rates_calls: list[tuple[str, int, int, int]] = []
        self.bars_available = True
        # Newest first, index 0 forming - the shape copy_rates_from_pos uses.
        self.bar_tape: list[dict[str, Any]] = [
            {
                "time": 1_785_000_000 + i * 300,
                "open": 3355.0 + i,
                "high": 3356.0 + i,
                "low": 3354.0 + i,
                "close": 3355.5 + i,
                "tick_volume": 100 + i,
            }
            for i in range(10)
        ]

    # MetaTrader's integer encoding for timeframes. Declared here so the
    # bridge's mapping is exercised rather than mocked away - M5 is 5 but H1
    # is 16385, and a hardcoded map would be wrong in a way tests never see.
    TIMEFRAME_M1 = 1
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 16385
    TIMEFRAME_H4 = 16388
    TIMEFRAME_D1 = 16408

    def copy_rates_from_pos(
        self, symbol: str, timeframe: int, start: int, count: int
    ) -> list[dict[str, Any]] | None:
        self.rates_calls.append((symbol, timeframe, start, count))
        if not self.bars_available:
            return None
        # Index 0 is the FORMING bar. The fake serves from a list where index
        # 0 is that bar, so a caller that forgets `start=1` gets it and the
        # test notices.
        return self.bar_tape[start : start + count]

    def initialize(self, **kwargs: Any) -> bool:
        self.initialized = self.init_ok
        return self.init_ok

    def login(self, login: int, password: str, server: str) -> bool:
        self.logged_in = self.login_ok
        return self.login_ok

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def last_error(self) -> tuple[int, str]:
        return (-1, "fake error")

    def terminal_info(self) -> Any:
        return FakeObj(trade_allowed=self.trade_allowed, connected=self.connected, build=4620)

    def account_info(self) -> Any:
        return FakeObj(
            login=self.account_login,
            server="ICMarketsSC-Demo",
            currency="USD",
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            margin_free=10000.0,
        )

    def positions_get(self, **kwargs: Any) -> Any:
        return self.open_positions

    def symbol_info_tick(self, symbol: str) -> Any:
        return FakeObj(bid=3349.5, ask=3350.5) if self.tick_available else None

    def symbol_info(self, symbol: str) -> Any:
        return FakeObj(point=0.01)

    def order_send(self, request: dict[str, Any]) -> Any:
        self.order_send_calls += 1
        self.sent.append(request)
        return FakeObj(
            retcode=self.next_retcode,
            price=request.get("price", 3350.5),
            volume=request.get("volume", 0.1),
            order=987654,
        )
