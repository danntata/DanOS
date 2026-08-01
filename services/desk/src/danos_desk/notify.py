"""Telegram alerts. What is worth waking someone for, and what is not.

THE FAILURE MODE THIS GUARDS AGAINST IS NOISE. A notifier that sends every
fill teaches you to swipe the notification away, and the one message that
mattered - the desk demoted itself at 3am, or the budget is gone and every
decision since has been kronos-only - arrives in the same stream you have
already learned to ignore. So there are exactly four things worth a push:

    DEMOTION        the desk lowered its own execution mode. Automatic, local,
                    and the single most important thing that can happen while
                    you are asleep.
    KILL SWITCH     everything stopped.
    BUDGET GONE     the governor is exhausted; every decision from here is
                    kronos-only until the day rolls.
    STALENESS       a symbol or the bridge has gone quiet past its threshold.

Fills are NOT notified. They belong on the dashboard, where you look when you
want them, rather than in a stream that has to stay meaningful.

SENDING IS BEST-EFFORT AND NEVER BLOCKS A DECISION. A Telegram outage must not
stop the desk from trading or from demoting: the alert is a copy of something
already written to the audit log, not the record itself. Every failure here is
swallowed and logged, deliberately.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

import httpx

log = logging.getLogger("danos.desk.notify")

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
API = "https://api.telegram.org"


class Alert(StrEnum):
    """Only what is worth interrupting someone for."""

    DEMOTION = "demotion"
    KILL_SWITCH = "kill_switch"
    BUDGET_EXHAUSTED = "budget_exhausted"
    STALENESS = "staleness"


ICONS: dict[Alert, str] = {
    Alert.DEMOTION: "⬇️",
    Alert.KILL_SWITCH: "🛑",
    Alert.BUDGET_EXHAUSTED: "💸",
    Alert.STALENESS: "⏳",
}


@runtime_checkable
class Notifier(Protocol):
    async def send(self, alert: Alert, title: str, detail: str) -> bool: ...  # pragma: no cover


@dataclass(slots=True)
class NullNotifier:
    """No Telegram configured. Records what WOULD have been sent.

    Not a silent no-op: the desk logs at warning that an alert had nowhere to
    go, because "no alerts arrived" and "no alerts were configured" look
    identical from a phone.
    """

    sent: list[tuple[Alert, str, str]] | None = None

    async def send(self, alert: Alert, title: str, detail: str) -> bool:
        if self.sent is None:
            self.sent = []
        self.sent.append((alert, title, detail))
        log.warning("ALERT (no notifier configured) %s: %s - %s", alert.value, title, detail)
        return False


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not token.strip() or not chat_id.strip():
            msg = "TelegramNotifier needs both a bot token and a chat id"
            raise ValueError(msg)
        self._token = token
        self._chat_id = chat_id
        self._client = client
        self._owns_client = client is None

    async def send(self, alert: Alert, title: str, detail: str) -> bool:
        """Best effort. Returns whether it landed; never raises.

        A Telegram outage must not stop the desk demoting itself. The alert is
        a copy of something already in the audit log - losing the copy is a
        nuisance, losing the demotion is not survivable.
        """
        text = f"{ICONS[alert]} <b>{html.escape(title)}</b>\n{html.escape(detail)}"
        try:
            client = self._client or httpx.AsyncClient(timeout=TIMEOUT)
            try:
                resp = await client.post(
                    # The token is a PATH element in Telegram's API - that is
                    # their design, not a choice here. It is why the URL must
                    # never be logged, and why errors below report the status
                    # only.
                    f"{API}/bot{self._token}/sendMessage",
                    json={
                        "chat_id": self._chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
            finally:
                if self._owns_client:
                    await client.aclose()
        except Exception as exc:  # noqa: BLE001 - an alert must never break the desk
            log.warning("telegram send failed: %s", type(exc).__name__)
            return False

        if resp.status_code != httpx.codes.OK:
            # THE `description` FIELD ONLY, never the raw body. Telegram echoes
            # the request URL on some errors and the URL contains the bot
            # token, which is why this used to log the status alone.
            #
            # But a bare "HTTP 400" is undiagnosable, and the failure is silent
            # by design - the desk must demote whether or not the alert lands.
            # So a misconfigured chat id looked exactly like a working one
            # until an incident, when the message that did not arrive was the
            # only symptom. Telegram's own description says "chat not found",
            # "bot was blocked by the user", "can't parse entities" - which is
            # the difference between a five-minute fix and an afternoon.
            log.warning(
                "telegram returned HTTP %s: %s",
                resp.status_code,
                self._describe(resp),
            )
            return False
        return True

    def _describe(self, resp: httpx.Response) -> str:
        """Telegram's `description`, with the token scrubbed for good measure.

        The field does not contain the URL, but this is the one place in the
        codebase where a leak would be silent and permanent - it goes to a log
        that gets pasted into issues - so it is redacted anyway rather than
        trusted to stay that way.
        """
        try:
            description = str(resp.json().get("description", ""))
        except ValueError:
            return "no description"
        return description.replace(self._token, "<token>") or "no description"

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


def build_notifier(get: Callable[[str], str | None]) -> Notifier:
    """From the vault, or a NullNotifier that says so.

    Takes a getter rather than a SecretStore so the desk does not import the
    config service to read two strings.

    A PARTIALLY configured pair raises. A token with no chat id is somebody's
    intent that did not land, and quietly running without alerts would hide
    that they believed alerting was on.
    """
    token = (get("telegram_bot_token") or "").strip()
    chat_id = (get("telegram_chat_id") or "").strip()

    if not token and not chat_id:
        log.warning("no Telegram configured; demotions and kill switches will NOT be pushed")
        return NullNotifier()

    if not token or not chat_id:
        missing = "telegram_chat_id" if token else "telegram_bot_token"
        msg = (
            f"Telegram is half-configured: {missing} is empty. Set it, or clear "
            f"both - running with alerts silently off is worse than either."
        )
        raise ValueError(msg)

    # SAY SO OUT LOUD. The absent case warns; without this the configured case
    # is silent, so "alerts are on" and "the warning scrolled past an hour ago"
    # look identical in a log. The chat id is not a secret - it is the
    # destination, and an operator checking whether alerts will reach THEM
    # needs to see which channel was chosen.
    log.info("Telegram alerts ON, chat %s - demotions and kill switches push here", chat_id)
    return TelegramNotifier(token, chat_id)
