"""The divergence rule. The most valuable line in the system.

LLM consensus is ONE epistemology, and it is agreeable by construction - a
debate can talk itself into a coherent, confident, wrong story. Kronos is a
different one: pattern statistics over millions of real candles, with no
narrative bias and no desire to be persuasive.

    agreement   both point the same way, both confident   ──► size x 1.0
    partial     same way, one of them weak                ──► size x 0.5
    DIVERGENCE  opposite directions                       ──► VETO. No trade.
    kronos_only governor exhausted, no narrative ran       ──► mandate decides

DISAGREEMENT IS A FIRST-CLASS SIGNAL, NOT NOISE TO AVERAGE AWAY. Averaging two
contradictory views produces a confident-looking number that neither method
supports, which is worse than either view alone. When the two epistemologies
disagree, the honest answer is that we do not know - and not knowing is a
perfectly good reason not to trade.

This module is pure. It decides nothing about money; it only classifies.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from danos_contracts import ConsensusOutcome, Side
from danos_contracts.events import ConsensusScore, DebateVerdict, KronosForecast

log = logging.getLogger("danos.decision.consensus")

# Below this, a view is present but too weak to corroborate anything.
WEAK_CONFIDENCE = 0.55

SIZE_MULTIPLIERS: dict[ConsensusOutcome, float] = {
    ConsensusOutcome.AGREEMENT: 1.0,
    ConsensusOutcome.PARTIAL: 0.5,
    ConsensusOutcome.DIVERGENCE: 0.0,
    # kronos_only keeps its size; whether it trades AT ALL is the mandate's
    # call, not a sizing decision smuggled in here.
    ConsensusOutcome.KRONOS_ONLY: 1.0,
}


def _kronos_side(forecast: KronosForecast) -> Side | None:
    if forecast.direction_prob_up > 0.5:
        return Side.BUY
    if forecast.direction_prob_up < 0.5:
        return Side.SELL
    return None  # an exact coin flip has no side


def _kronos_confidence(forecast: KronosForecast) -> float:
    """0.0 at a coin flip, 1.0 at certainty. 0.55 and 0.45 are equally weak."""
    return abs(forecast.direction_prob_up - 0.5) * 2.0


def classify(
    forecast: KronosForecast, verdict: DebateVerdict | None
) -> tuple[ConsensusOutcome, str | None]:
    """Classify the two views against each other. Returns (outcome, veto_reason)."""
    quant_side = _kronos_side(forecast)
    quant_conf = _kronos_confidence(forecast)

    if verdict is None:
        return ConsensusOutcome.KRONOS_ONLY, None

    if quant_side is None:
        return (
            ConsensusOutcome.DIVERGENCE,
            "Kronos is an exact coin flip; there is nothing for the narrative to corroborate",
        )

    if verdict.stance is None:
        return (
            ConsensusOutcome.PARTIAL,
            None,
        )

    if verdict.stance is not quant_side:
        # A DIVERGENCE REQUIRES TWO EPISTEMOLOGIES. If the council was handed
        # nothing but Kronos's own summary, its contrary stance is a language
        # model arguing with arithmetic it was shown - not a second view of the
        # world. Treating that as a veto would give the loudest weight in the
        # system to the least informed opinion in it, and treating it as
        # AGREEMENT would be worse still.
        #
        # So it degrades to PARTIAL: the desk sizes down because the two halves
        # did not line up, and does not claim a veto it cannot justify.
        if not verdict.had_independent_basis:
            return (
                ConsensusOutcome.PARTIAL,
                None,
            )
        return (
            ConsensusOutcome.DIVERGENCE,
            (
                f"narrative says {verdict.stance.value} at {verdict.confidence:.2f}, "
                f"Kronos says {quant_side.value} at {quant_conf:.2f}. Two "
                f"epistemologies disagreeing is information, not noise - no trade."
            ),
        )

    if quant_conf < WEAK_CONFIDENCE or verdict.confidence < WEAK_CONFIDENCE:
        return ConsensusOutcome.PARTIAL, None

    return ConsensusOutcome.AGREEMENT, None


def build(
    forecast: KronosForecast,
    verdict: DebateVerdict | None,
    *,
    max_dispersion: float,
) -> ConsensusScore:
    """Assemble the event the desk consumes.

    Stops and targets come from the SAMPLED extremes, never a fixed multiple:
    a stop placed where the model rarely went is one the model's own uncertainty
    justifies, which is the entire argument for sampling.
    """
    outcome, veto = classify(forecast, verdict)
    quant_side = _kronos_side(forecast)

    if outcome is ConsensusOutcome.DIVERGENCE or quant_side is None:
        return ConsensusScore(
            symbol=forecast.symbol,
            outcome=ConsensusOutcome.DIVERGENCE,
            action=None,
            confidence=0.0,
            size_multiplier=0.0,
            suggested_stop=None,
            suggested_target=None,
            kronos_direction_prob_up=forecast.direction_prob_up,
            narrative_confidence=verdict.confidence if verdict else None,
            veto_reason=veto,
        )

    long = quant_side is Side.BUY
    stop = forecast.low_p05 if long else forecast.high_p95
    target = forecast.high_p95 if long else forecast.low_p05

    # Dispersion narrows size on top of the outcome multiplier. Both are
    # ceilings; neither can enlarge a position.
    dispersion_scale = max(0.0, 1.0 - (forecast.dispersion / max_dispersion))
    size = SIZE_MULTIPLIERS[outcome] * dispersion_scale

    quant_conf = _kronos_confidence(forecast)
    confidence = quant_conf if verdict is None else (quant_conf + verdict.confidence) / 2.0

    return ConsensusScore(
        symbol=forecast.symbol,
        outcome=outcome,
        action=quant_side,
        confidence=round(min(1.0, confidence), 4),
        size_multiplier=round(min(1.0, size), 4),
        suggested_stop=Decimal(stop),
        suggested_target=Decimal(target),
        kronos_direction_prob_up=forecast.direction_prob_up,
        narrative_confidence=verdict.confidence if verdict else None,
        veto_reason=None,
    )
