"""System state events: mode transitions and health."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from danos_contracts.enums import DemotionTrigger, ExecutionMode, HealthState


class ModeTransition(BaseModel):
    """Promotion is shared, slow and human-confirmed. Demotion is local, instant
    and automatic - and MUST work while the desk is orphaned, which is exactly
    when it is most likely to be needed.
    """

    EVENT: ClassVar[str] = "mode.transition.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    from_mode: ExecutionMode
    to_mode: ExecutionMode
    promoted: bool = Field(description="False means demotion")

    trigger: DemotionTrigger | None = Field(
        default=None, description="Set on demotion, None on promotion"
    )
    metrics: dict[str, float] = Field(
        default_factory=dict, description="The numbers that justified this"
    )

    human_confirmed_by: str | None = Field(
        default=None,
        description="Promotion REQUIRES this. Machines do not promote themselves "
        "to your bank account.",
    )
    while_orphaned: bool = Field(
        default=False,
        description="True when the desk demoted itself with no brain reachable. "
        "Written to the local mode WAL first, Timescale second.",
    )


class SystemHealth(BaseModel):
    EVENT: ClassVar[str] = "system.health.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    service: str
    state: HealthState
    detail: str | None = None

    last_event_age_seconds: float | None = Field(default=None, ge=0)
    consumer_lag: int | None = Field(
        default=None,
        ge=0,
        description="Redis XINFO GROUPS lag. Above threshold the data service SKIPS "
        "a cycle rather than blocking or dropping.",
    )
    checked_at: datetime


class VaultKeyChanged(BaseModel):
    """Audit record for the credential vault.

    Records THAT a key changed and WHEN. NEVER the value, never a prefix of the
    value, never a hash that could be brute-forced against a known keyspace.
    A leaked key in the events table would be permanent - that table is
    append-only and never deleted.
    """

    EVENT: ClassVar[str] = "vault.key_changed.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    key_name: str = Field(description="The NAME only, e.g. 'anthropic_api_key'")
    group: str = Field(description="broker | llm | data | notifications | charts")
    action: str = Field(description="set | replaced | cleared")
    validated: bool | None = Field(
        default=None, description="Result of the post-save provider round-trip test"
    )
    changed_at: datetime
