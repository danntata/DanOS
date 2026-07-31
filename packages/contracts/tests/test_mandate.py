"""L3 mandate checks. Every reject path plus the pass path.

This is the safety layer. If these tests are wrong, real money is at risk, so
each check gets an explicit test rather than relying on a happy-path smoke test.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_contracts import (
    AssetClass,
    DeskState,
    ExecutionMode,
    Mandate,
    RejectReason,
    SymbolRule,
)


def _mandate(**overrides: object) -> Mandate:
    base: dict[str, object] = {
        "version": 1,
        "expires_at": datetime.now(UTC) + timedelta(days=30),
        "symbols": [
            SymbolRule(symbol="XAUUSD", asset_class=AssetClass.METAL, max_volume=Decimal("0.50")),
            SymbolRule(symbol="EURUSD", asset_class=AssetClass.FX, max_volume=Decimal("1.00")),
        ],
        "max_risk_pct_per_trade": 1.0,
        "daily_loss_cap": Decimal("200"),
        "max_open_exposure": Decimal("500"),
        "max_open_positions": 3,
        "max_orders_per_hour": 10,
        "drawdown_ceiling_pct": 8.0,
    }
    base.update(overrides)
    return Mandate(**base)  # type: ignore[arg-type]


def _state(**overrides: object) -> DeskState:
    base: dict[str, object] = {
        "equity": Decimal("10000"),
        "realised_pnl_today": Decimal("0"),
        "open_exposure": Decimal("0"),
        "open_position_count": 0,
        "orders_last_hour": 0,
        "peak_equity": Decimal("10000"),
        "reconciled": True,
        "kill_switch_active": False,
        "forecast_age_seconds": 10.0,
    }
    base.update(overrides)
    return DeskState(**base)  # type: ignore[arg-type]


def _check(mandate: Mandate, state: DeskState, **overrides: object) -> RejectReason | None:
    kwargs: dict[str, object] = {
        "symbol": "XAUUSD",
        "volume": Decimal("0.10"),
        "stop_loss": Decimal("3340"),
        "entry_price": Decimal("3350"),
        "mode": ExecutionMode.DEMO,
        "state": state,
    }
    kwargs.update(overrides)
    return mandate.check(**kwargs)  # type: ignore[arg-type]


class TestPasses:
    def test_clean_order_passes(self) -> None:
        assert _check(_mandate(), _state()) is None

    def test_volume_exactly_at_cap_passes(self) -> None:
        # Boundary: cap is inclusive. 0.50 is allowed, 0.51 is not.
        assert (
            _check(_mandate(), _state(), volume=Decimal("0.50"), stop_loss=Decimal("3349")) is None
        )


class TestAbsoluteBlocks:
    def test_kill_switch_blocks_everything(self) -> None:
        assert (
            _check(_mandate(), _state(kill_switch_active=True)) is RejectReason.KILL_SWITCH_ACTIVE
        )

    def test_kill_switch_beats_every_other_condition(self) -> None:
        # Even a perfectly valid order is refused. Kill means kill.
        state = _state(kill_switch_active=True, reconciled=False)
        assert _check(_mandate(), state) is RejectReason.KILL_SWITCH_ACTIVE

    def test_unreconciled_desk_blocks(self) -> None:
        assert _check(_mandate(), _state(reconciled=False)) is RejectReason.NOT_RECONCILED

    def test_expired_mandate_blocks(self) -> None:
        expired = _mandate(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        assert _check(expired, _state()) is RejectReason.MANDATE_EXPIRED

    @pytest.mark.parametrize("mode", [ExecutionMode.SHADOW, ExecutionMode.PAPER])
    def test_non_sending_modes_block(self, mode: ExecutionMode) -> None:
        assert _check(_mandate(), _state(), mode=mode) is RejectReason.MODE_FORBIDS_EXECUTION


class TestFreshness:
    def test_stale_forecast_blocks(self) -> None:
        assert _check(_mandate(), _state(forecast_age_seconds=901.0)) is RejectReason.STALE_FORECAST

    def test_kronos_only_rejected_by_default(self) -> None:
        # Default mandate does NOT accept a forecast with no narrative check.
        assert _check(_mandate(), _state(), kronos_only=True) is (
            RejectReason.CONSENSUS_DIVERGENCE_VETO
        )

    def test_kronos_only_allowed_when_mandate_opts_in(self) -> None:
        assert _check(_mandate(accept_kronos_only=True), _state(), kronos_only=True) is None


class TestInstrument:
    def test_symbol_not_in_mandate_blocks(self) -> None:
        assert _check(_mandate(), _state(), symbol="GBPJPY") is (RejectReason.SYMBOL_NOT_IN_MANDATE)

    def test_volume_over_cap_blocks(self) -> None:
        assert _check(_mandate(), _state(), volume=Decimal("0.51")) is RejectReason.SIZE_EXCEEDS_CAP

    def test_ten_times_mandate_size_blocks(self) -> None:
        # The deliberate-malformed-order drill from the PRD success criteria.
        assert _check(_mandate(), _state(), volume=Decimal("5.0")) is RejectReason.SIZE_EXCEEDS_CAP


class TestProtection:
    def test_missing_stop_loss_blocks(self) -> None:
        assert _check(_mandate(), _state(), stop_loss=None) is RejectReason.MISSING_STOP_LOSS


class TestRiskMaths:
    def test_risk_over_pct_cap_blocks(self) -> None:
        # 0.5 lots * 300 points = 150 risk on 10k equity = 1.5% > 1.0% cap
        assert (
            _check(_mandate(), _state(), volume=Decimal("0.50"), stop_loss=Decimal("3050"))
            is RejectReason.RISK_PCT_EXCEEDS_CAP
        )

    def test_daily_loss_cap_blocks(self) -> None:
        assert _check(_mandate(), _state(realised_pnl_today=Decimal("-200"))) is (
            RejectReason.DAILY_LOSS_CAP_REACHED
        )

    def test_drawdown_ceiling_blocks(self) -> None:
        # 10000 peak, 9200 now = 8% drawdown, at the ceiling
        state = _state(equity=Decimal("9200"), peak_equity=Decimal("10000"))
        assert _check(_mandate(), state) is RejectReason.DAILY_LOSS_CAP_REACHED

    def test_exposure_cap_blocks(self) -> None:
        # risk on the default order is 1.0, so 500 + 1 = 501 exceeds the 500 cap.
        assert _check(_mandate(), _state(open_exposure=Decimal("500"))) is (
            RejectReason.EXPOSURE_CAP_REACHED
        )

    def test_exposure_exactly_at_cap_passes(self) -> None:
        # Caps are inclusive, consistently with the volume cap.
        assert _check(_mandate(), _state(open_exposure=Decimal("499"))) is None

    def test_max_open_positions_blocks(self) -> None:
        assert _check(_mandate(), _state(open_position_count=3)) is (
            RejectReason.EXPOSURE_CAP_REACHED
        )

    def test_order_rate_cap_blocks(self) -> None:
        assert _check(_mandate(), _state(orders_last_hour=10)) is (
            RejectReason.ORDER_RATE_CAP_REACHED
        )


class TestStructuralGuarantee:
    def test_check_returns_only_none_or_reject_reason(self) -> None:
        """L3 has no code path that produces an approval.

        The only two things check() can return are None (forward the intent
        unmodified) and a RejectReason. There is no 'approved with adjustments'.
        """
        result = _check(_mandate(), _state())
        assert result is None or isinstance(result, RejectReason)

    def test_mandate_is_immutable(self) -> None:
        m = _mandate()
        with pytest.raises(ValueError, match="frozen"):
            m.max_risk_pct_per_trade = 99.0  # type: ignore[misc]

    def test_desk_state_is_immutable(self) -> None:
        s = _state()
        with pytest.raises(ValueError, match="frozen"):
            s.kill_switch_active = False  # type: ignore[misc]
