"""One assertion set, every adapter.

ReplayBroker and Mt5RestBridge are substituted for each other by config alone
(DANOS_BROKER). Nothing else in the system checks that they behave alike, so
this does: an adapter that satisfies the Protocol structurally but disagrees
about what `healthy()` means is a config flip away from production.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from danos_broker import BrokerAdapter, Mt5RestBridge, ReplayBroker, ReplayCosts
from danos_data.providers import Candle

sys.path.insert(0, str(Path(__file__).parents[1] / "mt5-bridge"))

from bridge_server import create_bridge_app  # noqa: E402
from broker_fakes import FakeMt5  # noqa: E402

TOKEN = "contract-token-not-real"  # danos:allow-secret
T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def tape(n: int = 20) -> list[Candle]:
    px = Decimal("3350")
    return [
        Candle(
            ts=T0 + timedelta(minutes=5 * i),
            open=px,
            high=px + 3,
            low=px - 3,
            close=px,
            volume=Decimal(100),
        )
        for i in range(n)
    ]


async def make_replay() -> BrokerAdapter:
    b = ReplayBroker(
        expected_login="REPLAY",
        default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
    )
    b.load_tape("XAUUSD", tape())
    await b.connect()
    return b


async def make_rest() -> BrokerAdapter:
    app = create_bridge_app(FakeMt5(), token=TOKEN, broker_label="mt5:Test")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b")
    bridge = Mt5RestBridge("http://b", token=TOKEN, expected_login="52983217", client=client)
    await bridge.connect()
    return bridge


Builder = Callable[[], Awaitable[BrokerAdapter]]

BUILDERS = [pytest.param(make_replay, id="replay"), pytest.param(make_rest, id="rest")]


@pytest.mark.parametrize("build", BUILDERS)
class TestEveryAdapterAgrees:
    async def test_it_satisfies_the_protocol(self, build: Builder) -> None:
        adapter = await build()
        assert isinstance(adapter, BrokerAdapter)

    async def test_it_reports_a_name_and_a_bound_login(self, build: Builder) -> None:
        adapter = await build()
        assert adapter.name
        assert adapter.expected_login

    async def test_healthy_returns_a_bool_and_never_raises(self, build: Builder) -> None:
        adapter = await build()
        assert isinstance(await adapter.healthy(), bool)

    async def test_money_is_decimal_not_float(self, build: Builder) -> None:
        """Balances that arrive as float disagree with the broker statement in
        the third decimal place, and nothing downstream would notice.

        NOTE: this replaced an `isinstance(info.login, str)` assertion that
        looked meaningful and was vacuous - AccountInfo.__post_init__ coerces
        login to str no matter what the adapter returns, so the test could
        never fail. A mutation that made the REST adapter return an int login
        passed it. Verified by mutation that THIS one does fail.
        """
        adapter = await build()
        info = await adapter.account()
        assert type(info.balance) is Decimal
        assert type(info.equity) is Decimal

    async def test_the_bound_login_matches_the_connected_account(self, build: Builder) -> None:
        """connect() is what enforces this. An adapter that connects to one
        account while claiming another is the failure the guard exists for."""
        adapter = await build()
        info = await adapter.account()
        assert info.login == adapter.expected_login

    async def test_positions_returns_a_list(self, build: Builder) -> None:
        adapter = await build()
        assert isinstance(await adapter.positions(), list)

    async def test_close_is_idempotent(self, build: Builder) -> None:
        adapter = await build()
        await adapter.close()
        await adapter.close()
