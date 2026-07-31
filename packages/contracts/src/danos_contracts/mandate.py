"""The mandate: one file, one enforcer.

    mandate.yaml   (SINGLE SOURCE OF TRUTH, versioned, never mutated in place)
         │
         └──► L3 validator ──► sits IN the order path
                               │
              order.intent.v1 ─┤
                               ├─► order.validated.v1   (intent embedded VERBATIM)
                               └─► order.rejected.v1    (RejectReason mandatory)

REV3 deleted the REV2 two-rulebook design. Because DanOS now owns every execution
adapter, L3 is genuinely in the path rather than advising from beside it. One place
a limit is defined. One thing that enforces it.

`check()` below IS L3. It is deliberately dumb: no ML, no LLM, no hot-reload from
the network, pure arithmetic against a YAML loaded at boot. Note that it can only
ever return a RejectReason or None. THERE IS NO RETURN VALUE MEANING "APPROVED WITH
CHANGES" - the caller either forwards the unmodified intent or drops it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from danos_contracts.enums import AssetClass, ExecutionMode, RejectReason


class SymbolRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    asset_class: AssetClass
    max_volume: Decimal = Field(gt=0, description="Lots for FX/metals")


class DeskState(BaseModel):
    """Runtime facts L3 needs. Supplied by the desk, never by the proposer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    equity: Decimal = Field(gt=0)
    realised_pnl_today: Decimal
    open_exposure: Decimal = Field(ge=0)
    open_position_count: int = Field(ge=0)
    orders_last_hour: int = Field(ge=0)
    peak_equity: Decimal = Field(gt=0)

    reconciled: bool = Field(description="False blocks everything - fail closed")
    kill_switch_active: bool = False
    forecast_age_seconds: float = Field(ge=0)


class Mandate(BaseModel):
    """Loaded at boot. Versioned. Never mutated in place - edits mint a new version."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=1)
    expires_at: datetime = Field(
        description="Time-bounded on purpose. An expired mandate stops trading, "
        "which looks identical to 'no signals today' - so expiry inside 7 days "
        "raises a Telegram warning and healthcheck tracks days remaining."
    )

    symbols: list[SymbolRule]

    max_risk_pct_per_trade: float = Field(gt=0, le=100)
    daily_loss_cap: Decimal = Field(gt=0, description="Absolute, in account currency")
    max_open_exposure: Decimal = Field(gt=0)
    max_open_positions: int = Field(gt=0)
    max_orders_per_hour: int = Field(gt=0)
    drawdown_ceiling_pct: float = Field(gt=0, le=100)

    accept_kronos_only: bool = Field(
        default=False,
        description="Whether to trade when the governor is exhausted and no debate ran. "
        "Default False: a forecast without a narrative check is half a decision.",
    )

    slippage_baseline_bps: float = Field(
        default=3.0, description="2x this over 20 fills is a demotion trigger"
    )
    max_forecast_age_seconds: float = Field(default=900.0)

    def symbol_rule(self, symbol: str) -> SymbolRule | None:
        return next((s for s in self.symbols if s.symbol == symbol), None)

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) >= self.expires_at

    def check(
        self,
        *,
        symbol: str,
        volume: Decimal,
        stop_loss: Decimal | None,
        entry_price: Decimal,
        mode: ExecutionMode,
        state: DeskState,
        kronos_only: bool = False,
    ) -> RejectReason | None:
        """L3. Returns a RejectReason, or None meaning the intent passes unmodified.

        Order matters: cheapest and most absolute checks first, so a killed desk
        never spends cycles evaluating position maths.
        """
        # --- absolute blocks -------------------------------------------------
        if state.kill_switch_active:
            return RejectReason.KILL_SWITCH_ACTIVE
        if not state.reconciled:
            return RejectReason.NOT_RECONCILED
        if self.is_expired():
            return RejectReason.MANDATE_EXPIRED
        if not mode.sends_broker_packets:
            return RejectReason.MODE_FORBIDS_EXECUTION

        # --- data freshness --------------------------------------------------
        if state.forecast_age_seconds > self.max_forecast_age_seconds:
            return RejectReason.STALE_FORECAST
        if kronos_only and not self.accept_kronos_only:
            return RejectReason.CONSENSUS_DIVERGENCE_VETO

        # --- instrument ------------------------------------------------------
        rule = self.symbol_rule(symbol)
        if rule is None:
            return RejectReason.SYMBOL_NOT_IN_MANDATE
        if volume > rule.max_volume:
            return RejectReason.SIZE_EXCEEDS_CAP

        # --- protection ------------------------------------------------------
        if stop_loss is None:
            return RejectReason.MISSING_STOP_LOSS

        # --- risk maths ------------------------------------------------------
        risk_per_unit = abs(entry_price - stop_loss)
        risk_amount = risk_per_unit * volume
        risk_pct = float(risk_amount / state.equity) * 100.0
        if risk_pct > self.max_risk_pct_per_trade:
            return RejectReason.RISK_PCT_EXCEEDS_CAP

        # --- account-level caps ----------------------------------------------
        if state.realised_pnl_today <= -self.daily_loss_cap:
            return RejectReason.DAILY_LOSS_CAP_REACHED

        drawdown_pct = float((state.peak_equity - state.equity) / state.peak_equity) * 100.0
        if drawdown_pct >= self.drawdown_ceiling_pct:
            return RejectReason.DAILY_LOSS_CAP_REACHED

        if state.open_exposure + risk_amount > self.max_open_exposure:
            return RejectReason.EXPOSURE_CAP_REACHED
        if state.open_position_count >= self.max_open_positions:
            return RejectReason.EXPOSURE_CAP_REACHED
        if state.orders_last_hour >= self.max_orders_per_hour:
            return RejectReason.ORDER_RATE_CAP_REACHED

        return None
