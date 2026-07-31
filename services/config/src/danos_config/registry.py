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
    LLM_PROVIDER = "llm_provider"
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
    #
    # PROVIDER-AGNOSTIC BY DESIGN. TradingAgents speaks OpenAI, Anthropic, Google,
    # xAI, DeepSeek, Qwen, GLM, MiniMax, OpenRouter and any OpenAI-compatible
    # endpoint, so hardcoding one vendor would be a self-inflicted constraint.
    #
    # All of these are OPTIONAL. The council is M3; data, forecast, the MT5 bridge
    # and the replay harness need no tokens at all. Without an LLM key the system
    # runs Kronos-only, and the mandate's accept_kronos_only (default False) then
    # independently refuses to trade on a forecast with no narrative check. Two
    # gates, neither of which is "we forgot".
    #
    # NOTE on subscriptions: a ChatGPT Plus/Pro or Claude subscription does NOT
    # grant API access. Subscription OAuth is scoped to interactive developer
    # tools (Codex CLI, Claude Code). A headless service billing per token needs
    # an API key. Anything claiming otherwise is driving a browser session.
    KeySpec(
        name="llm_provider",
        group=KeyGroup.LLM,
        label="LLM provider",
        required_by=("decision",),
        secret=False,
        optional=True,
        dormant_capability=(
            "Which vendor the council uses. One of: anthropic, openai, deepseek, "
            "groq, openrouter, google, ollama, openai_compatible. Unset means "
            "Kronos-only: no debates run and no tokens are spent."
        ),
    ),
    KeySpec(
        name="llm_api_key",
        group=KeyGroup.LLM,
        label="LLM API key (for the selected provider)",
        required_by=("decision",),
        optional=True,
        validator=ValidatorKind.LLM_PROVIDER,
        dormant_capability=(
            "The debate council. Without it Kronos still ranks every symbol, but "
            "no narrative check runs, so the divergence rule has only one "
            "epistemology to compare and the mandate refuses the trade."
        ),
        help_url="https://openrouter.ai/keys",
    ),
    KeySpec(
        name="llm_model",
        group=KeyGroup.LLM,
        label="Model id",
        required_by=("decision",),
        secret=False,
        optional=True,
        dormant_capability="Model id for the chosen provider, e.g. deepseek-chat.",
    ),
    KeySpec(
        name="llm_base_url",
        group=KeyGroup.LLM,
        label="Custom base URL (openai_compatible only)",
        required_by=("decision",),
        secret=False,
        optional=True,
        dormant_capability=(
            "Only needed for self-hosted or unusual endpoints (vLLM, LM Studio, "
            "llama.cpp). Known providers resolve their own URL."
        ),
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


def registry_fingerprint() -> str:
    """Short hash of the key catalogue, exposed on /health.

    Exists because a `docker compose build` can fail while `up -d` happily
    starts the previous image, giving a green deploy that serves stale code.
    Comparing this against the source on disk makes that visible in one line
    instead of after an hour of confusion.
    """
    import hashlib

    material = "|".join(
        f"{k.name}:{k.group.value}:{k.optional}:{k.secret}:{k.validator.value}" for k in REGISTRY
    )
    return hashlib.sha256(material.encode()).hexdigest()[:12]
