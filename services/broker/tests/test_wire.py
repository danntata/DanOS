"""The wire format. One definition, shared by client and server.

Two definitions of the same payload is how a client and server drift into
disagreeing about what a fill is, and the disagreement surfaces as a
mis-parsed price rather than an error.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from danos_broker.wire import AccountPayload, PositionPayload
from danos_contracts import Side


class TestAccountPayload:
    def test_login_is_coerced_to_str(self) -> None:
        """MetaTrader returns login as an INT. Fill.account_login is a
        Pydantic str and rejects an int outright, so the coercion has to
        happen at the boundary rather than two layers later."""
        payload = AccountPayload.model_validate(
            {
                "login": 52983217,
                "server": "ICMarketsSC-Demo",
                "currency": "USD",
                "balance": "10000.00",
                "equity": "10000.00",
                "margin_used": "0",
                "margin_free": "10000.00",
            }
        )
        assert payload.login == "52983217"
        assert isinstance(payload.login, str)

    def test_money_is_decimal_not_float(self) -> None:
        """A balance through binary floating point is a balance that
        disagrees with the broker statement."""
        payload = AccountPayload.model_validate(
            {
                "login": "1",
                "server": "s",
                "currency": "USD",
                "balance": "10000.10",
                "equity": "10000.10",
                "margin_used": "0",
                "margin_free": "10000.10",
            }
        )
        assert payload.balance == Decimal("10000.10")

    def test_an_unknown_field_is_refused(self) -> None:
        """extra='forbid': a server sending a field the client does not know
        about means the two have drifted, and silently ignoring it hides that."""
        with pytest.raises(ValueError, match="Extra inputs"):
            AccountPayload.model_validate(
                {
                    "login": "1",
                    "server": "s",
                    "currency": "USD",
                    "balance": "1",
                    "equity": "1",
                    "margin_used": "0",
                    "margin_free": "1",
                    "surprise": True,
                }
            )


class TestPositionPayload:
    def test_round_trips_through_json(self) -> None:
        original = PositionPayload(
            ticket="12345",
            symbol="XAUUSD",
            side=Side.BUY,
            volume=Decimal("0.10"),
            open_price=Decimal("3350.25"),
            stop_loss=Decimal("3340.00"),
            take_profit=None,
            opened_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
            unrealised=Decimal("-2.50"),
        )
        restored = PositionPayload.model_validate_json(original.model_dump_json())
        assert restored == original
        assert restored.take_profit is None
