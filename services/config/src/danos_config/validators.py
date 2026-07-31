"""Validate-on-save: prove a key works the moment it is entered.

This is the highest-DX element in the system. It converts "why isn't this working"
into a glance, and it turns the vault page into a readiness checklist rather than
a form you fill in and hope about.

Every validator is READ-ONLY against the provider. Nothing here places an order,
mutates state, or spends more than a trivial amount of quota.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import assert_never

import httpx

from danos_config.crypto import SecretStore
from danos_config.registry import KeySpec, ValidatorKind

log = logging.getLogger("danos.config.validate")

TIMEOUT = httpx.Timeout(10.0)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    detail: str
    tested: bool = True

    @classmethod
    def passed(cls, detail: str = "verified") -> ValidationResult:
        return cls(ok=True, detail=detail, tested=True)

    @classmethod
    def failed(cls, detail: str) -> ValidationResult:
        return cls(ok=False, detail=detail, tested=True)

    @classmethod
    def untested(cls, detail: str = "no validator for this key") -> ValidationResult:
        """NOT the same as passing.

        `tested=False` exists because an earlier version returned ok=True here,
        and the UI rendered it as "valid" - a credential reporting verified when
        nothing had verified it. "We did not check" and "we checked and it is
        good" must never render the same, least of all on a broker password.
        """
        return cls(ok=True, detail=detail, tested=False)


async def validate_key(spec: KeySpec, value: str, store: SecretStore) -> ValidationResult:
    """Dispatch to the right validator. Never raises - a failed check is data."""
    try:
        match spec.validator:
            case ValidatorKind.NONE:
                return ValidationResult.untested()
            case ValidatorKind.HTTP_BEARER:
                return await _http_bearer(spec, value)
            case ValidatorKind.HTTP_QUERY_KEY:
                return await _http_query_key(spec, value)
            case ValidatorKind.TELEGRAM:
                return await _telegram(value)
            case ValidatorKind.OLLAMA:
                return await _ollama(value)
            case ValidatorKind.LLM_PROVIDER:
                return await _llm_provider(value, store)
            case ValidatorKind.MT5_LOGIN:
                return _mt5(store)
            case unreachable:
                # NO `case _: return untested()` here. A wildcard would make this
                # match exhaustive to mypy forever, so a newly added
                # ValidatorKind would silently fall through and report every key
                # of that kind as unverified. assert_never makes the omission a
                # type error at CI instead.
                assert_never(unreachable)
    except httpx.TimeoutException:
        return ValidationResult.failed("provider timed out after 10s")
    except httpx.HTTPError as exc:
        return ValidationResult.failed(f"network error: {type(exc).__name__}")
    except Exception as exc:  # noqa: BLE001 - a validator must never take the service down
        log.warning("validator for %s raised %s", spec.name, type(exc).__name__)
        return ValidationResult.failed(f"validator error: {type(exc).__name__}")


async def _http_bearer(spec: KeySpec, value: str) -> ValidationResult:
    if not spec.validate_url:
        return ValidationResult.untested("no validate_url configured")
    # Anthropic wants x-api-key; most others want Authorization: Bearer.
    headers = (
        {"x-api-key": value, "anthropic-version": "2023-06-01"}
        if "anthropic" in spec.validate_url
        else {"Authorization": f"Bearer {value}"}
    )
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(spec.validate_url, headers=headers)
    if resp.status_code == httpx.codes.OK:
        return ValidationResult.passed(f"provider returned {resp.status_code}")
    if resp.status_code in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
        return ValidationResult.failed("provider rejected the key (401/403)")
    return ValidationResult.failed(f"unexpected status {resp.status_code}")


async def _http_query_key(spec: KeySpec, value: str) -> ValidationResult:
    if not spec.validate_url:
        return ValidationResult.untested("no validate_url configured")
    sep = "&" if "?" in spec.validate_url else "?"
    url = f"{spec.validate_url}{sep}api_key={value}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(url)
    if resp.status_code == httpx.codes.OK:
        return ValidationResult.passed("provider returned 200")
    return ValidationResult.failed(f"provider returned {resp.status_code}")


async def _telegram(token: str) -> ValidationResult:
    """getMe is read-only and confirms the token owns a live bot."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(f"https://api.telegram.org/bot{token}/getMe")
    if resp.status_code != httpx.codes.OK:
        return ValidationResult.failed(f"telegram returned {resp.status_code}")
    data = resp.json()
    if not data.get("ok"):
        return ValidationResult.failed("telegram rejected the token")
    username = data.get("result", {}).get("username", "?")
    return ValidationResult.passed(f"bot @{username}")


async def _ollama(endpoint: str) -> ValidationResult:
    base = endpoint.rstrip("/")
    if not base.startswith("http"):
        base = f"http://{base}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(f"{base}/api/tags")
    if resp.status_code != httpx.codes.OK:
        return ValidationResult.failed(f"ollama returned {resp.status_code}")
    models = [m["name"] for m in resp.json().get("models", [])]
    if not models:
        return ValidationResult.failed("ollama is reachable but has no models pulled")
    return ValidationResult.passed(f"{len(models)} model(s): {', '.join(models[:3])}")


# Every one of these except Anthropic and Google speaks the OpenAI wire format,
# so one validator covers the lot. Listing base URLs here rather than making the
# operator supply one is the difference between a dropdown and a support ticket.
LLM_ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "deepseek": "https://api.deepseek.com/v1/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
    "together": "https://api.together.xyz/v1/models",
    "mistral": "https://api.mistral.ai/v1/models",
    "xai": "https://api.x.ai/v1/models",
}


async def _llm_provider(api_key: str, store: SecretStore) -> ValidationResult:
    """Validate the API key against whichever provider is selected.

    Reads `llm_provider` from the store rather than guessing from the key's
    shape. Key prefixes are a vendor convention, not a contract, and guessing
    wrong produces a confidently wrong 'invalid'.
    """
    provider = (store.get("llm_provider") or "").strip().lower()
    if not provider:
        return ValidationResult.failed("set llm_provider first, then re-save this key")

    if provider == "ollama":
        return ValidationResult.untested("ollama needs no api key; set ollama_endpoint")

    if provider == "anthropic":
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.get(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            )
        if resp.status_code == httpx.codes.OK:
            return ValidationResult.passed("anthropic accepted the key")
        return ValidationResult.failed(f"anthropic returned {resp.status_code}")

    if provider == "google":
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": api_key},
            )
        if resp.status_code == httpx.codes.OK:
            return ValidationResult.passed("google accepted the key")
        return ValidationResult.failed(f"google returned {resp.status_code}")

    if provider == "openai_compatible":
        base = (store.get("llm_base_url") or "").strip().rstrip("/")
        if not base:
            return ValidationResult.failed("openai_compatible needs llm_base_url set")
        url = f"{base}/models"
    else:
        url = LLM_ENDPOINTS.get(provider, "")
        if not url:
            known = ", ".join([*sorted(LLM_ENDPOINTS), "anthropic", "google", "ollama"])
            return ValidationResult.failed(f"unknown provider {provider!r}; known: {known}")

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})

    if resp.status_code == httpx.codes.OK:
        try:
            count = len(resp.json().get("data", []))
        except (ValueError, AttributeError):
            count = 0
        return ValidationResult.passed(f"{provider} accepted the key ({count} models)")
    if resp.status_code in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
        return ValidationResult.failed(f"{provider} rejected the key ({resp.status_code})")
    return ValidationResult.failed(f"{provider} returned {resp.status_code}")


def _mt5(store: SecretStore) -> ValidationResult:
    """MT5 needs all three parts before anything can be checked.

    The real login test happens in the mt5-bridge container (Wine + RPyC), which
    the config service deliberately does not import - keeping the flakiest
    dependency in the system out of the process that holds every credential.
    """
    have = [n for n in ("mt5_login", "mt5_password", "mt5_server") if store.has(n)]
    if len(have) < 3:
        missing = sorted({"mt5_login", "mt5_password", "mt5_server"} - set(have))
        return ValidationResult.failed(f"incomplete: still need {', '.join(missing)}")
    return ValidationResult.untested("complete; mt5-bridge verifies the live login at startup")
