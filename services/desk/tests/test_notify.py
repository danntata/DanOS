"""Alerts, and the two ways a notifier fails badly.

One: it sends so much that the message that mattered arrives in a stream you
have learned to ignore. Two: it silently sends nothing, and "no alerts
arrived" looks exactly like "nothing went wrong".
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from danos_desk.notify import (
    Alert,
    NullNotifier,
    TelegramNotifier,
    build_notifier,
)

TOKEN = "8899000111:AAFAKE-token-for-tests-only-xxxxxxxxxx"  # danos:allow-secret
CHAT = "5471441931"


def vault(**entries: str) -> Callable[[str], str | None]:
    def get(name: str) -> str | None:
        return entries.get(name)

    return get


def notifier(handler: Callable[[httpx.Request], httpx.Response]) -> TelegramNotifier:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TelegramNotifier(TOKEN, CHAT, client=client)


class TestOnlyFourThingsAreWorthAPush:
    def test_fills_are_not_an_alert_type(self) -> None:
        """Fills belong on the dashboard. A notifier that pushes every fill
        trains you to swipe away the one that mattered."""
        assert {a.value for a in Alert} == {
            "demotion",
            "kill_switch",
            "budget_exhausted",
            "staleness",
        }


class TestSendingNeverBreaksTheDesk:
    async def test_a_transport_failure_returns_false_and_does_not_raise(self) -> None:
        """A Telegram outage must not stop the desk demoting itself. The alert
        is a COPY of something already in the audit log."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        assert await notifier(handler).send(Alert.DEMOTION, "t", "d") is False

    async def test_a_non_200_returns_false_and_does_not_raise(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"description": "unauthorized"})

        assert await notifier(handler).send(Alert.KILL_SWITCH, "t", "d") is False

    async def test_a_success_returns_true(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        assert await notifier(handler).send(Alert.DEMOTION, "t", "d") is True


class TestTheTokenIsNotLeaked:
    async def test_the_token_is_never_logged_on_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Telegram puts the token in the URL PATH - their design, not ours -
        so an error that echoes the URL leaks the bot."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text=f"Not Found: {request.url}")

        with caplog.at_level("WARNING"):
            await notifier(handler).send(Alert.DEMOTION, "t", "d")
        assert TOKEN not in caplog.text

    async def test_the_chat_id_goes_in_the_body_not_the_url(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = request.content.decode()
            return httpx.Response(200, json={"ok": True})

        await notifier(handler).send(Alert.DEMOTION, "t", "d")
        assert CHAT not in seen["url"]
        assert CHAT in seen["body"]


class TestMessagesAreEscaped:
    async def test_html_in_a_detail_cannot_break_the_message(self) -> None:
        """parse_mode is HTML, so an unescaped reason string containing < or &
        makes Telegram reject the whole message - losing the alert entirely."""
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = request.content.decode()
            return httpx.Response(200, json={"ok": True})

        await notifier(handler).send(Alert.STALENESS, "XAUUSD <stale>", "age > 900s & climbing")
        assert "&lt;stale&gt;" in seen["body"]
        assert "&amp;" in seen["body"]


class TestBuildingFromTheVault:
    def test_nothing_configured_gives_a_notifier_that_says_so(self) -> None:
        """Silence must be attributable. 'No alerts arrived' and 'no alerts
        were configured' look identical from a phone."""
        n = build_notifier(vault())
        assert isinstance(n, NullNotifier)

    async def test_the_null_notifier_records_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        n = NullNotifier()
        with caplog.at_level("WARNING"):
            landed = await n.send(Alert.DEMOTION, "demoted", "daily loss cap")
        assert landed is False
        assert n.sent == [(Alert.DEMOTION, "demoted", "daily loss cap")]
        assert "no notifier configured" in caplog.text

    def test_a_half_configured_pair_raises(self) -> None:
        """A token with no chat id is somebody's intent that did not land.
        Running with alerts silently off would hide that they believed
        alerting was on."""
        with pytest.raises(ValueError, match="telegram_chat_id"):
            build_notifier(vault(telegram_bot_token=TOKEN))
        with pytest.raises(ValueError, match="telegram_bot_token"):
            build_notifier(vault(telegram_chat_id=CHAT))

    def test_a_complete_pair_builds(self) -> None:
        n = build_notifier(vault(telegram_bot_token=TOKEN, telegram_chat_id=CHAT))
        assert isinstance(n, TelegramNotifier)

    def test_an_empty_token_is_refused_at_construction(self) -> None:
        with pytest.raises(ValueError, match="token"):
            TelegramNotifier("  ", CHAT)


class TestTheDeskActuallyAlerts:
    """A notifier nothing calls is the same as no notifier.

    Every other component in this project that was 'built but never wired'
    reported healthy while doing nothing - BRIDGE_STALENESS most recently. This
    asserts the desk reaches for the notifier on the path that matters.
    """

    async def test_a_demotion_pushes_an_alert(self, tmp_path: object) -> None:
        import inspect

        from danos_desk import service as desk_service

        src = inspect.getsource(desk_service.DeskService._maybe_demote)
        assert "_notify" in src, (
            "the demotion path must reach the notifier; a demotion at 3am is "
            "the single most important thing that can happen while asleep"
        )

    async def test_the_kill_switch_pushes_an_alert(self) -> None:
        import inspect

        from danos_desk import service as desk_service

        src = inspect.getsource(desk_service.DeskService)
        assert src.count("Alert.KILL_SWITCH") >= 1
