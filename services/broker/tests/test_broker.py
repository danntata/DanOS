"""Broker: the account guard, and the replay harness's honesty."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_broker import (
    AccountBoundBroker,
    AccountInfo,
    AccountMismatchError,
    BrokerAdapter,
    BrokerError,
    Position,
    ReplayBroker,
    ReplayCosts,
    mode_permits_send,
    slippage_bps,
)
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import Fill, OrderIntent, OrderValidated
from danos_data.providers import Candle

T0 = datetime(2026, 7, 15, tzinfo=UTC)


def bars(n: int, start: str = "3350", step: str = "1") -> list[Candle]:
    px = Decimal(start)
    d = Decimal(step)
    out = []
    for i in range(n):
        c = px + d * i
        out.append(Candle(ts=T0 + timedelta(minutes=5 * i), open=c, high=c + 5, low=c - 5, close=c))
    return out


def order(
    *,
    symbol: str = "XAUUSD",
    side: Side = Side.BUY,
    volume: str = "0.10",
    stop: str = "3340",
    target: str | None = "3380",
) -> OrderValidated:
    intent = OrderIntent(
        symbol=symbol,
        asset_class=AssetClass.METAL,
        side=side,
        order_type=OrderType.MARKET,
        volume=Decimal(volume),
        stop_loss=Decimal(stop),
        take_profit=Decimal(target) if target else None,
        mode=ExecutionMode.DEMO,
        strategy="test",
        confidence=0.8,
    )
    return OrderValidated(intent=intent, mandate_version=1, checks_passed=["all"])


class StubBroker:
    """Minimal adapter whose reported login is settable, so the guard can be
    driven into the exact failure it exists to prevent."""

    name = "stub"

    def __init__(self, login: str = "52983217") -> None:
        self.expected_login = login
        self.reported_login = login
        self.placed: list[OrderValidated] = []
        self.flattened = 0
        self.connected = False
        self.is_healthy = True

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def healthy(self) -> bool:
        return self.is_healthy

    async def account(self) -> AccountInfo:
        return AccountInfo(
            login=self.reported_login,
            server="stub",
            currency="USD",
            balance=Decimal(10_000),
            equity=Decimal(10_000),
            margin_used=Decimal(0),
            margin_free=Decimal(10_000),
        )

    async def positions(self) -> list[Position]:
        return []

    async def place(self, order: OrderValidated) -> Fill:
        self.placed.append(order)
        # A real adapter stamps the fill from its NORMALIZED account info, never
        # from raw venue output. MT5 hands back an int login; Fill.account_login
        # is a Pydantic str and rejects it outright.
        info = await self.account()
        return Fill(
            symbol=order.intent.symbol,
            side=order.intent.side,
            volume=order.intent.volume,
            fill_price=Decimal(3350),
            expected_price=Decimal(3350),
            slippage_bps=0.0,
            broker_order_id="stub-1",
            broker="stub",
            account_login=info.login,
            fee=Decimal(0),
            mode=ExecutionMode.DEMO,
            filled_at=T0,
        )

    async def flatten_all(self) -> list[Fill]:
        self.flattened += 1
        return []


class TestProtocol:
    def test_stub_and_replay_both_satisfy_the_protocol(self) -> None:
        assert isinstance(StubBroker(), BrokerAdapter)
        assert isinstance(ReplayBroker(), BrokerAdapter)

    def test_importing_needs_no_rpyc_or_wine(self) -> None:
        import sys

        assert "rpyc" not in sys.modules


class TestAccountGuard:
    """The wrong-account fill is silent, lands in someone else's book, and is
    typically discovered from a broker statement. Every one of these matters."""

    async def test_matching_account_places_normally(self) -> None:
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        await guard.place(order())
        assert len(stub.placed) == 1

    async def test_mismatched_account_REFUSES_and_sends_nothing(self) -> None:
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()

        stub.reported_login = "99999999"  # terminal re-logged elsewhere

        with pytest.raises(AccountMismatchError, match="REFUSING TO SEND"):
            await guard.place(order())
        assert stub.placed == [], "not one packet may reach the venue"

    async def test_the_error_names_both_accounts(self) -> None:
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        stub.reported_login = "11112222"

        with pytest.raises(AccountMismatchError) as exc:
            await guard.place(order())
        assert "11112222" in str(exc.value)
        assert "52983217" in str(exc.value)

    async def test_connect_fails_immediately_on_the_wrong_account(self) -> None:
        """Fail at startup, not at the first order."""
        stub = StubBroker(login="00000000")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        with pytest.raises(AccountMismatchError):
            await guard.connect()

    async def test_identity_is_rechecked_per_order_not_cached(self) -> None:
        """A cached identity is exactly what a mid-session re-login invalidates."""
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        await guard.place(order())  # fine

        stub.reported_login = "77777777"  # re-login mid-session
        with pytest.raises(AccountMismatchError):
            await guard.place(order())
        assert len(stub.placed) == 1

    async def test_flatten_is_guarded_too(self) -> None:
        """Closing someone else's positions is as bad as opening one."""
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        stub.reported_login = "88888888"

        with pytest.raises(AccountMismatchError):
            await guard.flatten_all()
        assert stub.flattened == 0

    async def test_health_goes_false_on_mismatch(self) -> None:
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        assert await guard.healthy()

        stub.reported_login = "33334444"
        assert not await guard.healthy(), "a misbound bridge is not healthy"

    async def test_mismatches_are_counted_for_alerting(self) -> None:
        stub = StubBroker(login="1")
        guard = AccountBoundBroker(stub, expected_login="1")
        await guard.connect()
        stub.reported_login = "2"
        for _ in range(3):
            with pytest.raises(AccountMismatchError):
                await guard.place(order())
        assert guard.mismatches_detected == 3

    def test_an_unbound_broker_cannot_be_constructed(self) -> None:
        with pytest.raises(ValueError, match="expected_login is required"):
            AccountBoundBroker(StubBroker(), expected_login="")

    async def test_an_int_login_from_mt5_does_not_read_as_a_mismatch(self) -> None:
        """MetaTrader returns the login as an int; the vault stores a string.

        A type difference must never render as an ACCOUNT difference - that
        would refuse every order on a correctly-bound bridge.
        """
        stub = StubBroker(login="52983217")
        guard = AccountBoundBroker(stub, expected_login="52983217")
        await guard.connect()
        stub.reported_login = 52983217  # type: ignore[assignment]
        await guard.place(order())  # must not raise
        assert guard.mismatches_detected == 0

    async def test_account_info_normalizes_an_int_login_to_str(self) -> None:
        """Coerced once at the boundary, so no consumer downstream has to be
        defensive. Without this an int flows past the guard (which compares with
        str() and is fine) and blows up when a Fill is constructed."""
        info = AccountInfo(
            login=52983217,  # type: ignore[arg-type]
            server="s",
            currency="USD",
            balance=Decimal(1),
            equity=Decimal(1),
            margin_used=Decimal(0),
            margin_free=Decimal(1),
        )
        assert info.login == "52983217"
        assert isinstance(info.login, str)


class TestSlippageSign:
    """Getting this backwards inverts the slippage demotion trigger: it would
    fire on good fills and stay silent on bad ones."""

    def test_buying_higher_than_expected_is_adverse(self) -> None:
        assert slippage_bps(expected=Decimal(100), filled=Decimal(101), side=Side.BUY) > 0

    def test_buying_lower_than_expected_is_favourable(self) -> None:
        assert slippage_bps(expected=Decimal(100), filled=Decimal(99), side=Side.BUY) < 0

    def test_selling_lower_than_expected_is_adverse(self) -> None:
        assert slippage_bps(expected=Decimal(100), filled=Decimal(99), side=Side.SELL) > 0

    def test_selling_higher_than_expected_is_favourable(self) -> None:
        assert slippage_bps(expected=Decimal(100), filled=Decimal(101), side=Side.SELL) < 0

    def test_perfect_fill_is_zero(self) -> None:
        assert slippage_bps(expected=Decimal(100), filled=Decimal(100), side=Side.BUY) == 0.0


class TestModeGate:
    @pytest.mark.parametrize("mode", [ExecutionMode.SHADOW, ExecutionMode.PAPER])
    def test_non_sending_modes_are_blocked(self, mode: ExecutionMode) -> None:
        assert not mode_permits_send(mode)

    @pytest.mark.parametrize(
        "mode", [ExecutionMode.DEMO, ExecutionMode.MICRO_LIVE, ExecutionMode.LIVE]
    )
    def test_sending_modes_are_allowed(self, mode: ExecutionMode) -> None:
        assert mode_permits_send(mode)


class TestReplayHonesty:
    """A harness that flatters itself is worse than no harness."""

    def _broker(self) -> ReplayBroker:
        b = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal("0.30")))
        b.load_tape("XAUUSD", bars(20))
        return b

    async def test_fills_on_the_NEXT_bar_not_the_signal_bar(self) -> None:
        """Filling on the bar that produced the signal is look-ahead bias, and
        the easiest way to build a backtest that looks superb and loses money."""
        b = self._broker()
        await b.connect()
        tape = bars(20)
        fill = await b.place(order())
        assert fill.expected_price == tape[1].open, "must fill on bar[1], not bar[0]"

    async def test_costs_always_work_against_you(self) -> None:
        b = self._broker()
        await b.connect()
        buy = await b.place(order(side=Side.BUY))
        assert buy.fill_price > buy.expected_price, "a buy fills worse, never better"

        b2 = self._broker()
        await b2.connect()
        sell = await b2.place(order(side=Side.SELL, stop="3380", target="3300"))
        assert sell.fill_price < sell.expected_price

    async def test_missing_costs_REFUSE_rather_than_guess(self) -> None:
        """A guessed spread makes every result quietly wrong in the strategy's
        favour."""
        b = ReplayBroker()  # no costs at all
        b.load_tape("XAUUSD", bars(20))
        await b.connect()
        with pytest.raises(BrokerError, match="no execution costs configured"):
            await b.place(order())

    async def test_stop_wins_when_a_bar_contains_both(self) -> None:
        """Intrabar order is unknowable from OHLC. Assuming the favourable one
        is how backtests manufacture edge that does not exist."""
        b = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        wide = [
            Candle(
                ts=T0,
                open=Decimal(3350),
                high=Decimal(3355),
                low=Decimal(3345),
                close=Decimal(3350),
            ),
            Candle(
                ts=T0 + timedelta(minutes=5),
                open=Decimal(3350),
                high=Decimal(3400),
                low=Decimal(3300),
                close=Decimal(3350),
            ),
            Candle(
                ts=T0 + timedelta(minutes=10),
                open=Decimal(3350),
                high=Decimal(3360),
                low=Decimal(3340),
                close=Decimal(3350),
            ),
        ]
        b.load_tape("XAUUSD", wide)
        await b.connect()
        await b.place(order(stop="3320", target="3380"))  # bar 1 spans BOTH
        b.advance("XAUUSD")

        assert b.stats.stops_hit == 1
        assert b.stats.targets_hit == 0

    async def test_tape_needs_at_least_two_bars(self) -> None:
        b = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        with pytest.raises(ValueError, match="at least 2 bars"):
            b.load_tape("XAUUSD", bars(1))

    async def test_exhausted_tape_raises_rather_than_inventing_a_price(self) -> None:
        b = ReplayBroker(default_costs=ReplayCosts(spread_points=Decimal(0)))
        b.load_tape("XAUUSD", bars(2))
        await b.connect()
        b.advance("XAUUSD")
        with pytest.raises(BrokerError, match="tape exhausted"):
            await b.place(order())

    async def test_commission_is_charged(self) -> None:
        b = ReplayBroker(
            default_costs=ReplayCosts(spread_points=Decimal(0), commission_per_lot=Decimal(7))
        )
        b.load_tape("XAUUSD", bars(20))
        await b.connect()
        before = (await b.account()).balance
        fill = await b.place(order(volume="1.0"))
        assert fill.fee == Decimal(7)
        assert (await b.account()).balance == before - Decimal(7)

    async def test_stats_accumulate_for_the_promotion_gate(self) -> None:
        b = self._broker()
        await b.connect()
        await b.place(order())
        assert b.stats.orders_placed == 1
        assert b.stats.slippage_samples
        assert b.stats.median_slippage_bps > 0, "adverse slippage is positive"
