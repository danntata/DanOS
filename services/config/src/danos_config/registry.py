"""The key catalogue: every credential DanOS needs, what needs it, and how to test it.

This is what turns the vault page from a form into a readiness checklist. The
`required_by` graph answers "what is blocked right now", and a missing OPTIONAL key
shows a dormant capability rather than an error.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class KeyGroup(StrEnum):
    BROKER = "broker"
    LLM = "llm"
    DATA = "data"
    NOTIFICATIONS = "notifications"


class ValidatorKind(StrEnum):
    """How to prove a key actually works, immediately on save."""

    NONE = "none"
    HTTP_BEARER = "http_bearer"
    HTTP_QUERY_KEY = "http_query_key"
    TELEGRAM = "telegram"
    OLLAMA = "ollama"
    MT5_LOGIN = "mt5_login"


@dataclass(frozen=True)
class KeySpec:
    name: str
    group: KeyGroup
    label: str
    required_by: tuple[str, ...]
    optional: bool = False
    secret: bool = True
    validator: ValidatorKind = ValidatorKind.NONE
    validate_url: str | None = None
    dormant_capability: str | None = field(
        default=None,
        metadata={"doc": "What you lose while this optional key is unset"},
    )
    help_url: str | None = None


REGISTRY: tuple[KeySpec, ...] = (
    # ── BROKER ───────────────────────────────────────────────────────────────
    KeySpec(
        name="mt5_login",
        group=KeyGroup.BROKER,
        label="IC Markets MT5 login",
        required_by=("desk", "mt5-bridge"),
        secret=False,  # an account number is an identifier, not a credential
        validator=ValidatorKind.MT5_LOGIN,
    ),
    KeySpec(
        name="mt5_password",
        group=KeyGroup.BROKER,
        label="IC Markets MT5 password",
        required_by=("desk", "mt5-bridge"),
        validator=ValidatorKind.MT5_LOGIN,
    ),
    KeySpec(
        name="mt5_server",
        group=KeyGroup.BROKER,
        label="IC Markets MT5 server",
        required_by=("desk", "mt5-bridge"),
        secret=False,
        validator=ValidatorKind.MT5_LOGIN,
    ),
    # ── LLM ──────────────────────────────────────────────────────────────────
    KeySpec(
        name="anthropic_api_key",
        group=KeyGroup.LLM,
        label="Anthropic API key",
        required_by=("decision",),
        validator=ValidatorKind.HTTP_BEARER,
        validate_url="https://api.anthropic.com/v1/models",
        help_url="https://console.anthropic.com/settings/keys",
    ),
    KeySpec(
        name="ollama_endpoint",
        group=KeyGroup.LLM,
        label="Ollama endpoint",
        required_by=("decision",),
        secret=False,
        optional=True,
        validator=ValidatorKind.OLLAMA,
        dormant_capability=(
            "Local model routing. Without it, sentiment and news classification "
            "fall back to the hosted model and burn governor budget faster."
        ),
    ),
    # ── DATA ─────────────────────────────────────────────────────────────────
    KeySpec(
        name="fred_api_key",
        group=KeyGroup.DATA,
        label="FRED API key (macro)",
        required_by=("data",),
        optional=True,
        validator=ValidatorKind.HTTP_QUERY_KEY,
        validate_url="https://api.stlouisfed.org/fred/series?series_id=DFF&file_type=json",
        dormant_capability="Macro context in debates. Free key, worth setting.",
        help_url="https://fredaccount.stlouisfed.org/apikeys",
    ),
    KeySpec(
        name="polygon_api_key",
        group=KeyGroup.DATA,
        label="Polygon API key",
        required_by=("data",),
        optional=True,
        validator=ValidatorKind.HTTP_BEARER,
        validate_url="https://api.polygon.io/v3/reference/tickers?limit=1",
        dormant_capability="Intraday equities and indices. FX and metals come from MT5.",
    ),
    # ── NOTIFICATIONS ────────────────────────────────────────────────────────
    KeySpec(
        name="telegram_bot_token",
        group=KeyGroup.NOTIFICATIONS,
        label="Telegram bot token",
        required_by=("desk", "telegram"),
        validator=ValidatorKind.TELEGRAM,
        help_url="https://core.telegram.org/bots#botfather",
    ),
    KeySpec(
        name="telegram_chat_id",
        group=KeyGroup.NOTIFICATIONS,
        label="Telegram chat id",
        required_by=("desk", "telegram"),
        secret=False,
    ),
)

BY_NAME: dict[str, KeySpec] = {k.name: k for k in REGISTRY}


def spec(name: str) -> KeySpec:
    try:
        return BY_NAME[name]
    except KeyError as exc:
        msg = f"unknown key {name!r}; not in the registry"
        raise KeyError(msg) from exc


def secret_names() -> frozenset[str]:
    """Names whose VALUES must never be logged, echoed, or written to events."""
    return frozenset(k.name for k in REGISTRY if k.secret)


def blocking_services(missing: set[str]) -> dict[str, list[str]]:
    """Which services cannot start, and which required keys they are waiting on."""
    blocked: dict[str, list[str]] = {}
    for name in missing:
        s = BY_NAME.get(name)
        if s is None or s.optional:
            continue
        for svc in s.required_by:
            blocked.setdefault(svc, []).append(name)
    return {svc: sorted(keys) for svc, keys in sorted(blocked.items())}


def env_var_name(key_name: str) -> str:
    """mt5_login -> DANOS_MT5_LOGIN"""
    return f"DANOS_{key_name.upper()}"
