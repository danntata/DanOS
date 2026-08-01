"""What crosses the bridge boundary. ONE definition, shared by both sides.

The client imports these and so does the server. Two hand-written copies of
the same payload is how a client and a server drift into disagreeing about
what a fill is - and the disagreement surfaces as a mis-parsed price, not as
an error.

`extra="forbid"` throughout, deliberately. A field the other side does not
recognise means the two have drifted, and quietly ignoring it converts a
version mismatch into a wrong number.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from danos_contracts import ExecutionMode, Side
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Wire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AccountPayload(_Wire):
    login: str
    server: str
    currency: str
    balance: Decimal
    equity: Decimal
    margin_used: Decimal
    margin_free: Decimal

    @field_validator("login", mode="before")
    @classmethod
    def _login_to_str(cls, v: object) -> str:
        # MetaTrader returns an int. Coerce ONCE, here, rather than making
        # every consumer downstream remember to.
        return str(v)


class PositionPayload(_Wire):
    ticket: str
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    opened_at: datetime
    unrealised: Decimal


class HealthPayload(_Wire):
    """Deliberately more than a boolean.

    `connected` means the terminal answers. `logged_in` means it has an
    account. `autotrading` means it will actually accept an order - without
    it every order is rejected with retcode 10027 while everything else looks
    perfectly healthy. Collapsing these into one flag is how that gets missed.
    """

    connected: bool
    logged_in: bool
    autotrading: bool
    login: str | None = None
    server: str | None = None
    terminal_build: int | None = None


class PlaceRequest(_Wire):
    """The validated order, plus the key that makes a retry safe."""

    order: dict[str, object] = Field(description="OrderValidated, JSON mode")
    idempotency_key: str = Field(min_length=8)


class FillPayload(_Wire):
    symbol: str
    side: Side
    volume: Decimal
    fill_price: Decimal
    expected_price: Decimal
    slippage_bps: float
    broker_order_id: str
    broker: str
    account_login: str
    fee: Decimal
    mode: ExecutionMode
    filled_at: datetime


class PlaceResponse(_Wire):
    fill: FillPayload
    replayed: bool = Field(
        default=False,
        description="True when this key was already filled and we returned the "
        "recorded answer rather than placing again.",
    )


class FlattenResponse(_Wire):
    fills: list[FillPayload]


class ErrorPayload(_Wire):
    """Errors carry a machine-readable kind.

    'Unreachable' and 'rejected' demand opposite responses - one is a
    staleness/demotion condition, the other is a decision the venue made - and
    a string message cannot be branched on reliably.
    """

    kind: str = Field(description="unavailable | rejected | mismatch | internal")
    detail: str
