"""Operator commands, and which direction they are allowed to travel freely.

THE ASYMMETRY IS THE WHOLE DESIGN, again. Demotion and the kill switch move
the system toward safety, so they are always accepted: no gate, no evidence
requirement, no second opinion. Promotion and rearm move it toward risk, so
they are re-validated at the moment they are APPLIED, not at the moment they
are requested.

That distinction matters because these commands cross a process boundary. The
admin page runs in one container and the desk in another, and a command can sit
in the queue while the world changes underneath it. An operator who clicked
"promote" on evidence that looked good ten minutes ago must not promote a desk
that has since started losing - so the runner re-runs the assessment before
acting, and a command that no longer passes is REFUSED rather than applied.

A KILL, by contrast, is never re-litigated. If it arrives late it is still
obeyed. The failure mode of an unnecessary kill is a flat book; the failure
mode of a refused kill is unbounded.

This module is pure vocabulary - no database, no transport. The two halves of
the queue live where they are used, so the admin surface gets INSERT and the
runner gets claim-and-complete, matching the grants each one actually holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from danos_contracts.enums import ExecutionMode


class ControlAction(StrEnum):
    KILL = "kill"
    REARM = "rearm"
    PROMOTE = "promote"
    DEMOTE = "demote"


# Toward safety: applied on arrival, whatever else is true.
SAFE_DIRECTION = frozenset({ControlAction.KILL, ControlAction.DEMOTE})
# Toward risk: re-validated against current evidence before it is applied.
RISK_DIRECTION = frozenset({ControlAction.PROMOTE, ControlAction.REARM})


@dataclass(frozen=True, slots=True)
class ControlCommand:
    action: ControlAction
    requested_by: str
    reason: str
    target_mode: ExecutionMode | None = None
    # What the OPERATOR ticked, not what the page was told to require. If this
    # were filled from the assessment it would acknowledge itself, and the
    # deliberate-confirmation step would be a formality the code performs on
    # the human's behalf.
    acknowledged: tuple[str, ...] = ()
    id: int | None = None
    requested_at: datetime | None = None

    def __post_init__(self) -> None:
        # A NAMED HUMAN ON EVERY COMMAND, INCLUDING KILLS. The kill is never
        # refused for want of a name, but "who stopped the desk at 3am" is the
        # first question asked afterwards and the log is the only place it can
        # be answered.
        if not self.requested_by.strip():
            msg = "every control command needs requested_by"
            raise ValueError(msg)
        if not self.reason.strip():
            msg = "every control command needs a reason"
            raise ValueError(msg)
        if self.action is ControlAction.PROMOTE and self.target_mode is None:
            # Without a target, "promote" means "one step up from wherever you
            # happen to be" - which is a different instruction by the time it
            # is applied if a demotion landed in between.
            msg = "promote must name the target mode it was authorised for"
            raise ValueError(msg)

    @property
    def toward_safety(self) -> bool:
        return self.action in SAFE_DIRECTION

    @property
    def needs_revalidation(self) -> bool:
        return self.action in RISK_DIRECTION


@runtime_checkable
class ControlQueue(Protocol):
    """What the admin surface needs: put a command in, list what it sent."""

    async def enqueue(self, command: ControlCommand) -> int: ...  # pragma: no cover

    async def recent(self, limit: int) -> list[dict[str, object]]: ...  # pragma: no cover


@runtime_checkable
class ControlDrain(Protocol):
    """What the runner needs: take commands, report what became of them, and
    supply the evidence a risk-direction command is re-validated against.

    `claim` must hand a command to exactly one caller even with two runners
    running, which is why the implementation is an UPDATE ... RETURNING rather
    than a SELECT followed by an UPDATE.

    `evidence` is on THIS protocol rather than passed into the loop because a
    command must be judged against the world as it is when it is applied, not
    as it was when the loop was constructed.
    """

    async def claim(self) -> list[ControlCommand]: ...  # pragma: no cover

    async def complete(
        self, command_id: int, *, applied: bool, detail: str
    ) -> None: ...  # pragma: no cover

    async def evidence(self, mode: ExecutionMode) -> Any: ...  # pragma: no cover

    async def publish_assessment(  # pragma: no cover
        self,
        *,
        mode: ExecutionMode,
        to_mode: ExecutionMode | None,
        ready: bool,
        summary: str,
        unmet: list[str],
        acks: list[str],
        evidence: dict[str, Any],
        killed: bool,
        kill_reason: str | None = None,
    ) -> None: ...
