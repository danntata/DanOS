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

import httpx

from danos_config.crypto import SecretStore
from danos_config.registry import KeySpec, ValidatorKind

log = logging.getLogger("danos.config.validate")

TIMEOUT = httpx.Timeout(10.0)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    detail: str

    @classmethod
    def passed(cls, detail: str = "verified") -> ValidationResult:
        return cls(ok=True, detail=detail)

    @classmethod
    def failed(cls, detail: str) -> ValidationResult:
        return cls(ok=False, detail=detail)

    @classmethod
    def untested(cls, detail: str = "no validator for this key") -> ValidationResult:
        return cls(ok=True, detail=detail)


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
            case ValidatorKind.MT5_LOGIN:
                return _mt5(store)
            case _:
                return ValidationResult.untested()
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
