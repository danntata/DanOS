"""MT5 bridge, driven entirely by a fake namespace.

No Wine, no terminal, no RPyC. The Mt5Namespace Protocol is the seam: every
branch below - including the retcodes that cost real afternoons - is exercised
on a plain laptop.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from danos_broker import AccountBoundBroker, AccountMismatchError, BrokerAdapter, BrokerError
from danos_broker.adapter import BrokerUnavailableError
from danos_broker.mt5 import MAGIC, RETCODE_MEANINGS, Mt5Bridge, Mt5Credentials
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated

CREDS = Mt5Credentials(login="52983217", password="hunter2", server="ICMarketsSC-Demo")


class _Obj:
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
        return _Obj(trade_allowed=self.trade_allowed)

    def account_info(self) -> Any:
        return _Obj(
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
        return _Obj(bid=3349.5, ask=3350.5) if self.tick_available else None

    def symbol_info(self, symbol: str) -> Any:
        return _Obj(point=0.01)

    def order_send(self, request: dict[str, Any]) -> Any:
        self.sent.append(request)
        return _Obj(
            retcode=self.next_retcode,
            price=request.get("price", 3350.5),
            volume=request.get("volume", 0.1),
            order=987654,
        )


def bridge(fake: FakeMt5 | None = None, **kw: Any) -> tuple[Mt5Bridge, FakeMt5]:
    f = fake or FakeMt5()
    return Mt5Bridge(CREDS, namespace=f, **kw), f


def order(*, side: Side = Side.BUY, volume: str = "0.10") -> OrderValidated:
    # Stops and targets flip with side, and OrderIntent enforces it: a SELL
    # whose target sits above its stop is a trade that can only lose.
    stop, target = (
        (Decimal("3340"), Decimal("3380"))
        if side is Side.BUY
        else (Decimal("3360"), Decimal("3320"))
    )
    intent = OrderIntent(
        symbol="XAUUSD",
        asset_class=AssetClass.METAL,
        side=side,
        order_type=OrderType.MARKET,
        volume=Decimal(volume),
        stop_loss=stop,
        take_profit=target,
        mode=ExecutionMode.DEMO,
        strategy="slk-continuation",
        confidence=0.81,
    )
    return OrderValidated(intent=intent, mandate_version=1, checks_passed=["all"])


class TestCredentials:
    def test_all_three_parts_are_required(self) -> None:
        for bad in (
            {"login": "", "password": "p", "server": "s"},
            {"login": "l", "password": "", "server": "s"},
            {"login": "l", "password": "p", "server": ""},
        ):
            with pytest.raises(ValueError, match="login, password AND server"):
                Mt5Credentials(**bad)  # type: ignore[arg-type]

    def test_satisfies_the_broker_protocol(self) -> None:
        b, _ = bridge()
        assert isinstance(b, BrokerAdapter)


class TestConnect:
    async def test_happy_path(self) -> None:
        b, f = bridge()
        await b.connect()
        assert f.initialized and f.logged_in

    async def test_initialize_failure_is_unavailable_not_a_rejection(self) -> None:
        """Unreachable is a staleness/demotion condition; a rejection is a
        decision. They must not be the same exception."""
        b, f = bridge()
        f.init_ok = False
        with pytest.raises(BrokerUnavailableError, match="initialize"):
            await b.connect()

    async def test_login_failure_names_the_account_and_server(self) -> None:
        b, f = bridge()
        f.login_ok = False
        with pytest.raises(BrokerUnavailableError) as exc:
            await b.connect()
        assert "52983217" in str(exc.value)
        assert "ICMarketsSC-Demo" in str(exc.value)

    async def test_failed_login_shuts_the_terminal_down(self) -> None:
        b, f = bridge()
        f.login_ok = False
        with pytest.raises(BrokerUnavailableError):
            await b.connect()
        assert f.shutdown_calls == 1, "must not leave a half-open terminal"

    async def test_AUTOTRADING_DISABLED_is_caught_at_startup(self) -> None:
        """THE classic silent killer: connection healthy, account fine, every
        order rejected. Catching it at connect() instead of at the first trade
        is worth an afternoon."""
        b, f = bridge()
        f.trade_allowed = False
        with pytest.raises(BrokerError, match="AUTOTRADING DISABLED"):
            await b.connect()

    async def test_missing_namespace_is_unavailable(self) -> None:
        b = Mt5Bridge(CREDS, namespace=None)
        with pytest.raises(BrokerUnavailableError, match="no MetaTrader5 namespace"):
            await b.connect()


class TestStaleness:
    async def test_starts_infinitely_stale(self) -> None:
        b, _ = bridge()
        assert b.seconds_since_last_success == float("inf")
        assert b.is_stale

    async def test_a_successful_call_refreshes_it(self) -> None:
        b, _ = bridge()
        await b.connect()
        assert b.seconds_since_last_success < 1.0
        assert not b.is_stale

    async def test_stale_bridge_reports_unhealthy(self) -> None:
        """RPyC connections die quietly. Without this the desk waits on a
        terminal that stopped answering an hour ago."""
        b, _ = bridge(staleness_seconds=-1.0)  # everything is instantly stale
        await b.connect()
        assert not await b.healthy()

    async def test_unconnected_bridge_is_unhealthy(self) -> None:
        b, _ = bridge()
        assert not await b.healthy()


class TestOrders:
    async def test_market_buy_builds_the_right_request(self) -> None:
        b, f = bridge()
        await b.connect()
        await b.place(order())

        req = f.sent[-1]
        assert req["action"] == 1  # TRADE_ACTION_DEAL
        assert req["type"] == 0  # BUY
        assert req["price"] == 3350.5  # the ASK
        assert req["sl"] == 3340.0
        assert req["magic"] == MAGIC
        assert req["type_filling"] == 1  # IOC, broader venue support than FOK

    async def test_sell_uses_the_bid(self) -> None:
        b, f = bridge()
        await b.connect()
        await b.place(order(side=Side.SELL))
        assert f.sent[-1]["type"] == 1
        assert f.sent[-1]["price"] == 3349.5

    async def test_comment_is_truncated_to_the_mt5_limit(self) -> None:
        b, f = bridge()
        await b.connect()
        await b.place(order())
        assert len(f.sent[-1]["comment"]) <= 31

    async def test_fill_stamps_the_normalized_account_login(self) -> None:
        """MT5 returns an int login; Fill.account_login is a Pydantic str."""
        b, _ = bridge()
        await b.connect()
        fill = await b.place(order())
        assert fill.account_login == "52983217"
        assert isinstance(fill.account_login, str)

    async def test_missing_tick_is_a_clear_error(self) -> None:
        b, f = bridge()
        await b.connect()
        f.tick_available = False
        with pytest.raises(BrokerError, match="Market Watch"):
            await b.place(order())

    @pytest.mark.parametrize("retcode", sorted(RETCODE_MEANINGS))
    async def test_every_mapped_retcode_raises_with_its_meaning(self, retcode: int) -> None:
        """A bare 'order failed, retcode 10027' costs an afternoon."""
        b, f = bridge()
        await b.connect()
        f.next_retcode = retcode
        with pytest.raises(BrokerError) as exc:
            await b.place(order())
        assert str(retcode) in str(exc.value)
        assert RETCODE_MEANINGS[retcode][:20] in str(exc.value)

    async def test_unmapped_retcode_still_raises(self) -> None:
        b, f = bridge()
        await b.connect()
        f.next_retcode = 99999
        with pytest.raises(BrokerError, match="unmapped retcode"):
            await b.place(order())

    async def test_autotrading_disabled_message_is_actionable(self) -> None:
        assert "AutoTrading button" in RETCODE_MEANINGS[10027]


class TestFlatten:
    def _position(self, ticket: int = 111, side_type: int = 0) -> Any:
        return _Obj(
            ticket=ticket,
            symbol="XAUUSD",
            type=side_type,
            volume=0.1,
            price_open=3350.0,
            sl=3340.0,
            tp=3380.0,
            time=1_770_000_000,
            profit=5.0,
        )

    async def test_closes_an_open_position(self) -> None:
        b, f = bridge()
        await b.connect()
        f.open_positions = [self._position()]
        fills = await b.flatten_all()
        assert len(fills) == 1
        assert f.sent[-1]["position"] == 111
        assert f.sent[-1]["type"] == 1, "closing a BUY sends a SELL"

    async def test_partial_failure_RAISES_rather_than_claiming_success(self) -> None:
        """A kill switch that silently half-worked is worse than one that failed
        loudly: the operator believes they are flat and are not."""
        b, f = bridge()
        await b.connect()
        f.open_positions = [self._position()]
        f.next_retcode = 10006  # rejected
        with pytest.raises(BrokerError, match="could not close"):
            await b.flatten_all()

    async def test_nothing_open_is_not_an_error(self) -> None:
        b, _ = bridge()
        await b.connect()
        assert await b.flatten_all() == []


class TestPositions:
    async def test_maps_mt5_types_to_sides(self) -> None:
        b, f = bridge()
        await b.connect()
        f.open_positions = [
            _Obj(
                ticket=1,
                symbol="XAUUSD",
                type=0,
                volume=0.1,
                price_open=3350.0,
                sl=3340.0,
                tp=3380.0,
                time=1_770_000_000,
                profit=1.0,
            ),
            _Obj(
                ticket=2,
                symbol="EURUSD",
                type=1,
                volume=0.2,
                price_open=1.08,
                sl=1.09,
                tp=1.07,
                time=1_770_000_000,
                profit=-1.0,
            ),
        ]
        got = await b.positions()
        assert [p.side for p in got] == [Side.BUY, Side.SELL]

    async def test_zero_stops_map_to_none_not_zero(self) -> None:
        b, f = bridge()
        await b.connect()
        f.open_positions = [
            _Obj(
                ticket=1,
                symbol="XAUUSD",
                type=0,
                volume=0.1,
                price_open=3350.0,
                sl=0.0,
                tp=0.0,
                time=1_770_000_000,
                profit=0.0,
            )
        ]
        p = (await b.positions())[0]
        assert p.stop_loss is None, "a 0.0 stop means NO stop, not a stop at zero"
        assert p.take_profit is None


class TestGuardedInPractice:
    """The bridge is only ever reached through AccountBoundBroker."""

    async def test_a_relogged_terminal_cannot_place(self) -> None:
        b, f = bridge()
        guard = AccountBoundBroker(b, expected_login="52983217")
        await guard.connect()

        f.account_login = 99999999  # terminal re-logged out from under us

        with pytest.raises(AccountMismatchError):
            await guard.place(order())
        assert f.sent == [], "not one order_send may reach the terminal"
