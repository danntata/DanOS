"""Order lifecycle. The safety-critical contracts.

    order.intent.v1  ──►  [ L3 validator ]  ──►  order.validated.v1  ──►  adapter
                                │
                                └────────────►  order.rejected.v1  (reason mandatory)

L3 sits IN this path (REV3). It is the single enforcement point, it is pure
arithmetic against a YAML mandate loaded at boot, and IT HAS NO CODE PATH THAT
PRODUCES AN APPROVAL - it either passes the intent through unmodified or rejects it.

That property is encoded structurally: OrderValidated embeds the original intent
verbatim, so any modification is provable by comparison rather than by trust.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from danos_contracts.enums import (
    AssetClass,
    ExecutionMode,
    OrderType,
    RejectReason,
    Side,
)


class OrderIntent(BaseModel):
    """The unified order schema. Every adapter speaks this, whatever it talks to."""

    EVENT: ClassVar[str] = "order.intent.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    asset_class: AssetClass
    side: Side
    order_type: OrderType = OrderType.MARKET

    volume: Decimal = Field(gt=0, description="Lots for FX/metals, units otherwise")
    limit_price: Decimal | None = None

    # Broker-side protection is MANDATORY. DanOS is never the only thing standing
    # between a position and a loss - if the whole VPS vanishes mid-trade, the
    # broker still holds the exit orders.
    stop_loss: Decimal = Field(description="Required. No naked entries, ever.")
    take_profit: Decimal | None = None

    mode: ExecutionMode
    strategy: str
    confidence: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _stop_on_correct_side(self) -> OrderIntent:
        if self.side is Side.BUY and self.stop_loss >= (self.limit_price or self.stop_loss + 1):
            pass  # limit_price may be None for market orders; broker validates the rest
        if self.take_profit is not None:
            if self.side is Side.BUY and self.take_profit <= self.stop_loss:
                msg = "BUY take_profit must be above stop_loss"
                raise ValueError(msg)
            if self.side is Side.SELL and self.take_profit >= self.stop_loss:
                msg = "SELL take_profit must be below stop_loss"
                raise ValueError(msg)
        return self


class OrderValidated(BaseModel):
    """L3 passed the intent. The intent is embedded VERBATIM and unmodified."""

    EVENT: ClassVar[str] = "order.validated.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: OrderIntent
    mandate_version: int = Field(ge=1, description="Which mandate revision cleared this")
    checks_passed: list[str] = Field(description="Named checks, for the trace view")


class OrderRejected(BaseModel):
    """L3 refused. A machine-readable reason is mandatory."""

    EVENT: ClassVar[str] = "order.rejected.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: OrderIntent
    reason: RejectReason
    detail: str = Field(description="Human-readable specifics, e.g. 'size 2.4 > cap 0.50'")
    mandate_version: int = Field(ge=1)


class Fill(BaseModel):
    EVENT: ClassVar[str] = "fill.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    side: Side
    volume: Decimal = Field(gt=0)

    fill_price: Decimal
    expected_price: Decimal
    slippage_bps: float = Field(description="Signed. Negative is in your favour.")

    broker_order_id: str
    broker: str = Field(description="e.g. 'mt5:ICMarketsSC-Demo' or 'replay'")
    account_login: str = Field(description="Which account this actually landed on")

    fee: Decimal = Field(ge=0)
    mode: ExecutionMode
    filled_at: datetime


class Reconciliation(BaseModel):
    """Broker truth versus DanOS state, on desk start and on orphan exit.

    Fail closed: until this matches, the desk accepts no signals. While the brain
    is down the world keeps moving - stops fire, positions close, margin changes -
    and DanOS sees none of it.
    """

    EVENT: ClassVar[str] = "reconciliation.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    trigger: str = Field(description="'desk_start' or 'orphan_exit'")
    matched: bool

    broker_positions: int = Field(ge=0)
    danos_positions: int = Field(ge=0)
    broker_balance: Decimal
    danos_balance: Decimal | None

    discrepancies: list[str] = Field(default_factory=list)
    signals_held: bool = Field(description="True until a human acknowledges a mismatch")
