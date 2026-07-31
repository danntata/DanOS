"""The council: the narrative epistemology, behind a port.

    ranker ──► governor grants ──► COUNCIL ──► verdict ──► consensus
                                     │
                                     └─ fails? no verdict at all. Not a neutral
                                        one, not a hedged one. See below.

ABSTENTION AND FAILURE ARE NOT THE SAME THING, and collapsing them is the
expensive mistake available here:

    stance=None   the council read the setup and declined to take a side.
                  That is a real, informative answer - one epistemology says
                  "unclear" while Kronos says "up" - and consensus.classify
                  scores it PARTIAL, at half size.

    CouncilError  the request timed out, the key was wrong, the JSON did not
                  parse. We learned NOTHING. There is no narrative view to
                  compare against, so the honest outcome is KRONOS_ONLY and the
                  mandate decides whether a single-epistemology signal trades.

If a timeout were mapped onto stance=None, a broken API key would quietly
authorise half-size trades all day while every dashboard showed a working
council. The loop therefore catches CouncilError and passes `None` to
consensus, exactly as if no council were configured at all.

`Council | None` is also the real state of the system today: with no LLM
provider in the vault there is no council, no tokens are spent, and every
candidate reaches the desk as kronos_only.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Protocol, runtime_checkable

from danos_contracts import Side
from danos_contracts.events import DebateRequest, DebateVerdict

log = logging.getLogger("danos.decision.council")


class CouncilError(RuntimeError):
    """The debate did not produce a usable verdict.

    Deliberately NOT a verdict with low confidence. "I could not ask" and "I
    asked and the answer was weak" justify different position sizes.
    """


@runtime_checkable
class Council(Protocol):
    """One deliberation, one verdict.

    Implementations MUST report the tokens they actually consumed, because the
    governor reserves an estimate up front and settles against the real number.
    A council that under-reports usage makes the drift detector - the thing that
    tells us the estimator is broken - report that everything is fine.
    """

    @property
    def model(self) -> str: ...  # pragma: no cover

    async def deliberate(self, request: DebateRequest) -> DebateVerdict: ...  # pragma: no cover


class FakeCouncil:
    """Deterministic council for tests. No network, no tokens, no cost.

    Every knob here exists because some test needs to drive a specific branch of
    the divergence rule: agreement, abstention, outright disagreement, and
    failure. Randomness would make those branches flaky rather than proven.
    """

    def __init__(
        self,
        *,
        stance: Side | None = Side.BUY,
        confidence: float = 0.80,
        tokens_in: int = 8_000,
        tokens_out: int = 2_000,
        fail_with: str | None = None,
        model: str = "fake-council",
    ) -> None:
        if not 0.0 <= confidence <= 1.0:
            msg = "confidence must be between 0 and 1"
            raise ValueError(msg)
        self._stance = stance
        self._confidence = confidence
        self._tokens_in = tokens_in
        self._tokens_out = tokens_out
        self._fail_with = fail_with
        self._model = model
        self.calls: list[DebateRequest] = []

    @property
    def model(self) -> str:
        return self._model

    async def deliberate(self, request: DebateRequest) -> DebateVerdict:
        self.calls.append(request)
        if self._fail_with is not None:
            raise CouncilError(self._fail_with)

        stance_label = "abstain" if self._stance is None else self._stance.value
        return DebateVerdict(
            symbol=request.symbol,
            stance=self._stance,
            confidence=self._confidence,
            agent_votes={"macro": stance_label, "technical": stance_label},
            transcript_ref=f"fake:{request.symbol}:{len(self.calls)}",
            tokens_in=self._tokens_in,
            tokens_out=self._tokens_out,
            # The governor computes real cost from real pricing; a fake must not
            # invent a number that competes with it.
            cost_usd_actual=Decimal(0),
            model=self._model,
        )


class ContraryCouncil:
    """Always takes the side OPPOSITE to the quant view.

    Exists to make the divergence veto easy to provoke in tests without
    hand-computing which way a given forecast points.
    """

    def __init__(self, *, confidence: float = 0.80) -> None:
        self._confidence = confidence
        self.calls: list[DebateRequest] = []

    @property
    def model(self) -> str:
        return "contrary-council"

    async def deliberate(self, request: DebateRequest) -> DebateVerdict:
        self.calls.append(request)
        # The request carries the quant summary; the ranker only sends
        # candidates Kronos already liked, so "up" appears for a long view.
        quant_long = "up" in request.forecast_summary.lower()
        stance = Side.SELL if quant_long else Side.BUY
        return DebateVerdict(
            symbol=request.symbol,
            stance=stance,
            confidence=self._confidence,
            agent_votes={"macro": stance.value},
            transcript_ref=f"contrary:{request.symbol}",
            tokens_in=8_000,
            tokens_out=2_000,
            cost_usd_actual=Decimal(0),
            model=self.model,
        )
