"""The desk view.

Almost every test here is about the same failure: a number that renders
confidently on evidence that does not support it. A P&L of 0.00 from an empty
table, a drawdown of 0% from no samples, an open-position count of 0 from a
desk that died an hour ago. Each of those reads as a calm, working account.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from danos_dashboard.app import create_app, desk_to_json
from danos_dashboard.readmodel import DeskDetail, EquityPoint, FillRow, Reading
from danos_dashboard.sources import FakeSource

from conftest import TEST_PASSWORD

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def point(minutes: int, equity: str, balance: str, dd: float = 0.0) -> EquityPoint:
    return EquityPoint(
        ts=T0 + timedelta(minutes=minutes),
        equity=Decimal(equity),
        balance=Decimal(balance),
        drawdown_pct=dd,
    )


def fill(*, slippage: float = 0.0, fee: str = "0.50", side: str = "buy") -> FillRow:
    return FillRow(
        ts=T0,
        symbol="XAUUSD",
        side=side,
        volume=Decimal("0.01"),
        fill_price=Decimal("3355.20"),
        expected_price=Decimal("3355.00"),
        slippage_bps=slippage,
        fee=Decimal(fee),
        mode="demo",
        trace_id="t-1",
    )


class TestPnlRefusesToGuess:
    def test_no_equity_samples_gives_no_pnl(self) -> None:
        """NOT Decimal(0). Zero is a claim that the account is flat; an empty
        table supports no claim at all."""
        assert DeskDetail(window_hours=24).pnl is None

    def test_one_equity_sample_gives_no_pnl(self) -> None:
        """A single sample is a starting point. A change needs two."""
        detail = DeskDetail(window_hours=24, equity_curve=[point(0, "10000", "10000")])
        assert detail.pnl is None

    def test_two_samples_give_the_balance_delta(self) -> None:
        detail = DeskDetail(
            window_hours=24,
            equity_curve=[point(0, "10000", "10000"), point(60, "10120", "10080")],
        )
        assert detail.pnl == Decimal(80)

    def test_pnl_uses_balance_not_equity(self) -> None:
        """Equity includes unrealised P&L on open positions, which swings with
        the mark. Balance is what the account actually banked."""
        detail = DeskDetail(
            window_hours=24,
            equity_curve=[point(0, "10000", "10000"), point(60, "9500", "10300")],
        )
        assert detail.pnl == Decimal(300)

    def test_a_loss_is_negative_not_absolute(self) -> None:
        detail = DeskDetail(
            window_hours=24,
            equity_curve=[point(0, "10000", "10000"), point(60, "9800", "9800")],
        )
        assert detail.pnl == Decimal(-200)

    def test_pnl_is_not_a_sum_over_fills(self) -> None:
        """Fills are unpaired - an open position has an entry and no exit - so
        summing them produces 'money that changed hands', not profit. Fills
        present, equity absent, must still be None."""
        detail = DeskDetail(window_hours=24, fills=[fill(), fill(side="sell")])
        assert detail.pnl is None


class TestDrawdownAndCosts:
    def test_no_samples_gives_no_drawdown(self) -> None:
        assert DeskDetail(window_hours=24).max_drawdown_pct is None

    def test_drawdown_is_the_worst_point_not_the_last(self) -> None:
        """A desk that dipped 8% and recovered still had an 8% drawdown. Taking
        the final sample would report a clean run."""
        detail = DeskDetail(
            window_hours=24,
            equity_curve=[
                point(0, "10000", "10000", 0.0),
                point(30, "9200", "10000", 8.0),
                point(60, "10050", "10050", 0.0),
            ],
        )
        assert detail.max_drawdown_pct == 8.0

    def test_fees_total_across_fills(self) -> None:
        detail = DeskDetail(window_hours=24, fills=[fill(fee="0.50"), fill(fee="1.25")])
        assert detail.fees == Decimal("1.75")

    def test_fees_are_decimal_not_float(self) -> None:
        """A cost summed through binary floating point disagrees with the
        broker statement, which is the one document that settles arguments."""
        detail = DeskDetail(window_hours=24, fills=[fill(fee="0.10")] * 3)
        assert detail.fees == Decimal("0.30")
        assert isinstance(detail.fees, Decimal)


class TestSlippageBias:
    def test_no_fills_gives_no_bias(self) -> None:
        assert DeskDetail(window_hours=24).slippage_bias_bps is None
        assert DeskDetail(window_hours=24).worst_slippage_bps is None

    def test_symmetric_slippage_averages_to_about_zero(self) -> None:
        detail = DeskDetail(window_hours=24, fills=[fill(slippage=2.0), fill(slippage=-2.0)])
        assert detail.slippage_bias_bps == pytest.approx(0.0)

    def test_a_consistent_adverse_bias_survives_the_average(self) -> None:
        """THE POINT OF THE SIGNED MEAN. A mean of absolute values reports 2.0
        for both this venue and the symmetric one above - identical numbers for
        a venue that is skimming us and one that is merely noisy."""
        detail = DeskDetail(window_hours=24, fills=[fill(slippage=2.0), fill(slippage=2.0)])
        assert detail.slippage_bias_bps == pytest.approx(2.0)

    def test_the_worst_fill_is_reported_separately(self) -> None:
        """An average of many good fills hides the one that was terrible."""
        detail = DeskDetail(
            window_hours=24,
            fills=[fill(slippage=0.1), fill(slippage=0.1), fill(slippage=45.0)],
        )
        assert detail.slippage_bias_bps == pytest.approx(15.066, abs=0.01)
        assert detail.worst_slippage_bps == 45.0


class TestOpenPositionsCarryProvenance:
    def test_absent_is_not_zero(self) -> None:
        """'0 positions' and 'the desk stopped reporting an hour ago' are the
        same integer and opposite situations."""
        payload = desk_to_json(DeskDetail(window_hours=24), now=T0)
        assert payload["open_positions"]["value"] is None
        assert payload["open_positions"]["status"] == "absent"

    def test_a_stale_count_is_labelled_stale(self) -> None:
        detail = DeskDetail(
            window_hours=24,
            open_positions=Reading(value=3, observed_at=T0 - timedelta(hours=4)),
        )
        payload = desk_to_json(detail, now=T0)
        assert payload["open_positions"]["value"] == 3
        assert payload["open_positions"]["status"] == "stale"

    def test_a_fresh_zero_is_live(self) -> None:
        detail = DeskDetail(
            window_hours=24,
            open_positions=Reading(value=0, observed_at=T0 - timedelta(minutes=2)),
        )
        payload = desk_to_json(detail, now=T0)
        assert payload["open_positions"]["value"] == 0
        assert payload["open_positions"]["status"] == "live"


class TestSerialisation:
    def test_null_pnl_stays_null_through_json(self) -> None:
        """If it became 0 here, every honesty test above would be undone by
        the last step before the screen."""
        assert desk_to_json(DeskDetail(window_hours=24), now=T0)["pnl"] is None

    def test_money_crosses_the_wire_as_a_string(self) -> None:
        """float(Decimal('10000.10')) is 10000.099999999999. A dashboard that
        disagrees with the ledger in the third decimal is a dashboard nobody
        trusts about anything."""
        detail = DeskDetail(
            window_hours=24,
            equity_curve=[point(0, "10000.00", "10000.00"), point(60, "10000.10", "10000.10")],
        )
        payload = desk_to_json(detail, now=T0)
        assert payload["pnl"] == "0.10"
        assert isinstance(payload["equity_curve"][0]["equity"], str)

    def test_any_data_is_false_on_an_untouched_desk(self) -> None:
        payload = desk_to_json(DeskDetail(window_hours=24), now=T0)
        assert payload["any_data"] is False

    def test_equity_point_count_is_reported(self) -> None:
        """The page uses it to say WHY the P&L is missing, rather than showing
        a bare dash."""
        detail = DeskDetail(window_hours=24, equity_curve=[point(0, "1", "1")])
        assert desk_to_json(detail, now=T0)["equity_points"] == 1


@pytest.fixture
async def signed_in() -> AsyncIterator[httpx.AsyncClient]:
    source = FakeSource()
    source.desk_detail_value = DeskDetail(
        window_hours=24,
        equity_curve=[point(0, "10000", "10000"), point(60, "10080", "10080")],
        fills=[fill(slippage=1.5)],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(source)), base_url="http://ui"
    ) as c:
        await c.post("/login", data={"password": TEST_PASSWORD})
        yield c


class TestHttpSurface:

    async def test_the_desk_page_needs_a_session(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(FakeSource())), base_url="http://ui"
        ) as anon:
            assert (await anon.get("/api/desk")).status_code == 401

    async def test_the_api_returns_the_detail(self, signed_in: httpx.AsyncClient) -> None:
        resp = await signed_in.get("/api/desk")
        assert resp.status_code == 200
        assert resp.json()["pnl"] == "80"

    async def test_an_absurd_window_is_refused_not_clamped_silently(
        self, signed_in: httpx.AsyncClient
    ) -> None:
        """A 10-year window on a hypertable is a full history scan every poll."""
        assert (await signed_in.get("/api/desk?hours=99999")).status_code == 422
        assert (await signed_in.get("/api/desk?hours=0")).status_code == 422

    async def test_the_page_renders(self, signed_in: httpx.AsyncClient) -> None:
        resp = await signed_in.get("/desk", headers={"Accept": "text/html"})
        assert resp.status_code == 200
        assert "Profit &amp; loss" in resp.text

    async def test_the_desk_page_is_reachable_from_mission_control(
        self, signed_in: httpx.AsyncClient
    ) -> None:
        """A page nobody can navigate to is a page nobody looks at."""
        resp = await signed_in.get("/", headers={"Accept": "text/html"})
        assert 'href="/desk"' in resp.text

    async def test_the_desk_view_adds_no_write_route(self) -> None:
        """The read-only guarantee has to survive every new page."""
        app = create_app(FakeSource())
        allowed = {"/login", "/logout"}
        for route in app.routes:
            methods: set[str] = getattr(route, "methods", set()) or set()
            path = getattr(route, "path", "")
            if path in allowed:
                continue
            assert not (methods & {"POST", "PUT", "PATCH", "DELETE"}), path
