"""Envelope, enums, and the event registry."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from danos_contracts import (
    AssetClass,
    Envelope,
    ExecutionMode,
    OrderType,
    Side,
    new_trace,
)
from danos_contracts.events import EVENT_REGISTRY, MarketSnapshot, OrderIntent, OrderValidated
from pydantic import ValidationError


def _snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id="01J000000000000000000SNAP",
        symbol="XAUUSD",
        asset_class=AssetClass.METAL,
        venue="ICMarketsSC-Demo",
        timeframe="5m",
        bar_count=500,
        first_bar_ts=datetime(2026, 7, 1, tzinfo=UTC),
        last_bar_ts=datetime(2026, 7, 2, tzinfo=UTC),
        last_close=Decimal("3350.25"),
        session_open=True,
    )


class TestEnvelope:
    def test_round_trip(self) -> None:
        trace = new_trace()
        env = Envelope.wrap(_snapshot(), trace_id=trace, producer="data@0.1.0")
        raw = env.model_dump_json()
        back = Envelope[MarketSnapshot].model_validate_json(raw)
        assert back.trace_id == trace
        assert back.event == "market.snapshot.v1"
        assert back.payload.symbol == "XAUUSD"
        assert back.payload.last_close == Decimal("3350.25")

    def test_event_taken_from_payload_class(self) -> None:
        env = Envelope.wrap(_snapshot(), trace_id=new_trace(), producer="data@0.1.0")
        assert env.event == "market.snapshot.v1"

    def test_unknown_field_is_rejected(self) -> None:
        # Silent tolerance of unknown fields is how drift goes unnoticed.
        with pytest.raises(ValidationError):
            Envelope[MarketSnapshot].model_validate(
                {
                    "event": "market.snapshot.v1",
                    "trace_id": new_trace(),
                    "producer": "data@0.1.0",
                    "payload": _snapshot().model_dump(),
                    "surprise": "unexpected",
                }
            )

    def test_missing_trace_id_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Envelope[MarketSnapshot].model_validate(
                {
                    "event": "market.snapshot.v1",
                    "producer": "data@0.1.0",
                    "payload": _snapshot().model_dump(),
                }
            )

    def test_envelope_is_frozen(self) -> None:
        env = Envelope.wrap(_snapshot(), trace_id=new_trace(), producer="data@0.1.0")
        with pytest.raises(ValidationError):
            env.trace_id = "tampered"  # type: ignore[misc]

    def test_ids_are_unique_and_sortable(self) -> None:
        ids = [
            Envelope.wrap(_snapshot(), trace_id=new_trace(), producer="d@1").id for _ in range(50)
        ]
        assert len(set(ids)) == 50
        assert ids == sorted(ids), "ULIDs must be lexicographically sortable by creation order"


class TestRegistry:
    def test_every_registered_topic_ends_in_a_version(self) -> None:
        for topic in EVENT_REGISTRY:
            assert topic.endswith(".v1"), f"{topic} is unversioned"

    def test_no_duplicate_topics(self) -> None:
        from danos_contracts.events import _MODELS

        topics = [m.EVENT for m in _MODELS]  # type: ignore[attr-defined]
        assert len(topics) == len(set(topics))

    def test_event_is_a_classvar_not_a_field(self) -> None:
        """If EVENT is a Pydantic field, the topic gets duplicated into every
        serialized payload and Envelope.wrap cannot read it off the class."""
        for model in EVENT_REGISTRY.values():
            assert "EVENT" not in model.model_fields, f"{model.__name__}.EVENT is a field"

    def test_crypto_is_absent_from_asset_classes(self) -> None:
        """REV3 premise 6. The enum is the enforcement point: an instrument that
        cannot be classified cannot be traded."""
        values = {m.value for m in AssetClass}
        assert "crypto" not in values
        assert not any("coin" in v or "btc" in v for v in values)


class TestExecutionMode:
    def test_ordering(self) -> None:
        assert ExecutionMode.SHADOW.rank < ExecutionMode.PAPER.rank
        assert ExecutionMode.MICRO_LIVE.rank < ExecutionMode.LIVE.rank

    def test_demote_goes_one_level(self) -> None:
        assert ExecutionMode.LIVE.demote() is ExecutionMode.MICRO_LIVE
        assert ExecutionMode.DEMO.demote() is ExecutionMode.PAPER

    def test_demote_floors_at_shadow(self) -> None:
        assert ExecutionMode.SHADOW.demote() is ExecutionMode.SHADOW

    def test_shadow_and_paper_send_no_packets(self) -> None:
        assert not ExecutionMode.SHADOW.sends_broker_packets
        assert not ExecutionMode.PAPER.sends_broker_packets
        assert ExecutionMode.DEMO.sends_broker_packets

    def test_only_micro_live_and_above_risk_real_money(self) -> None:
        assert not ExecutionMode.DEMO.risks_real_money
        assert ExecutionMode.MICRO_LIVE.risks_real_money
        assert ExecutionMode.LIVE.risks_real_money

    def test_more_restrictive_comparison(self) -> None:
        assert ExecutionMode.PAPER.is_more_restrictive_than(ExecutionMode.LIVE)
        assert not ExecutionMode.LIVE.is_more_restrictive_than(ExecutionMode.PAPER)


class TestOrderIntent:
    def _intent(self, **kw: object) -> OrderIntent:
        base: dict[str, object] = {
            "symbol": "XAUUSD",
            "asset_class": AssetClass.METAL,
            "side": Side.BUY,
            "order_type": OrderType.MARKET,
            "volume": Decimal("0.10"),
            "stop_loss": Decimal("3340"),
            "take_profit": Decimal("3385"),
            "mode": ExecutionMode.DEMO,
            "strategy": "kronos-blend",
            "confidence": 0.81,
        }
        base.update(kw)
        return OrderIntent(**base)  # type: ignore[arg-type]

    def test_stop_loss_is_required(self) -> None:
        with pytest.raises(ValidationError):
            self._intent(stop_loss=None)

    def test_buy_take_profit_must_be_above_stop(self) -> None:
        with pytest.raises(ValidationError, match="above stop_loss"):
            self._intent(take_profit=Decimal("3300"))

    def test_sell_take_profit_must_be_below_stop(self) -> None:
        with pytest.raises(ValidationError, match="below stop_loss"):
            self._intent(side=Side.SELL, stop_loss=Decimal("3360"), take_profit=Decimal("3400"))

    def test_validated_embeds_intent_verbatim(self) -> None:
        """OrderValidated carries the original intent unchanged, so any modification
        by the validator is provable by comparison rather than taken on trust."""
        intent = self._intent()
        validated = OrderValidated(intent=intent, mandate_version=1, checks_passed=["all"])
        assert validated.intent == intent
        assert validated.intent.model_dump() == intent.model_dump()
