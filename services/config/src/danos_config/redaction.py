"""Redaction enforced at the writer, not by convention.

A leaked key in the `events` table would be PERMANENT - that table is append-only
and never deleted. So redaction cannot be a discipline that a tired engineer
remembers to apply. It is a filter every log record and every event payload
passes through on the way out.

    log record ──► SecretRedactingFilter ──► handler
    event payload ─► redact_mapping() ────► TimescaleDB

Values are matched literally. Any registered secret value appearing anywhere in a
message, an argument, a traceback or a payload is replaced with a marker.
"""

from __future__ import annotations

import logging
from typing import Any

REDACTED = "[REDACTED]"
_MIN_REDACTABLE_LEN = 6  # below this, a "secret" is too short to match safely


class SecretRegistry:
    """Live set of secret values to scrub. Updated whenever the vault changes."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def track(self, value: str | None) -> None:
        if value and len(value) >= _MIN_REDACTABLE_LEN:
            self._values.add(value)

    def untrack(self, value: str | None) -> None:
        if value:
            self._values.discard(value)

    def clear(self) -> None:
        self._values.clear()

    def scrub(self, text: str) -> str:
        for v in self._values:
            if v in text:
                text = text.replace(v, REDACTED)
        return text

    def __len__(self) -> int:
        return len(self._values)


SECRETS = SecretRegistry()


class SecretRedactingFilter(logging.Filter):
    """Attach to every handler. Scrubs message, args, and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = SECRETS.scrub(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: _scrub_any(v) for k, v in record.args.items()}
            else:
                record.args = tuple(_scrub_any(a) for a in record.args)
        if record.exc_text:
            record.exc_text = SECRETS.scrub(record.exc_text)
        return True


def _scrub_any(value: Any) -> Any:
    return SECRETS.scrub(value) if isinstance(value, str) else value


def redact_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    """Deep-scrub a dict before it is written to `events` or returned over HTTP."""
    out: dict[str, Any] = {}
    for key, value in payload.items():
        out[key] = _redact_value(value)
    return out


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return SECRETS.scrub(value)
    if isinstance(value, dict):
        return redact_mapping(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


def install(logger: logging.Logger | None = None) -> None:
    """Install the filter on a logger's handlers, and on the root by default."""
    target = logger or logging.getLogger()
    filt = SecretRedactingFilter()
    for handler in target.handlers:
        if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
            handler.addFilter(filt)
    if not any(isinstance(f, SecretRedactingFilter) for f in target.filters):
        target.addFilter(filt)
