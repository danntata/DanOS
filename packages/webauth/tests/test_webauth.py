"""Auth for the operator surfaces.

Two properties carry everything:

  1. FAIL CLOSED. No password configured means refuse to serve, never serve
     openly. The opposite default is how an internal tool ends up on a tailnet
     with a write endpoint for broker credentials.

  2. DENY BY DEFAULT. The gate guards every path and subtracts a short
     allowlist. Guarding a list of protected paths fails open the moment
     someone adds a route - which is precisely how /openapi.json ended up
     unauthenticated on the MT5 bridge.
"""

from __future__ import annotations

import httpx
import pytest
from danos_webauth import (
    AuthConfig,
    AuthError,
    LoginThrottle,
    build_auth,
    hash_password,
    issue_session,
    verify_password,
    verify_session,
)
from danos_webauth.middleware import install_auth
from fastapi import FastAPI

PASSWORD = "correct-horse-battery-staple"  # danos:allow-secret
SECRET = "a" * 48  # danos:allow-secret


def app_with_auth() -> FastAPI:
    app = FastAPI()

    @app.get("/")
    async def index() -> dict[str, str]:
        return {"page": "secret"}

    @app.get("/keys")
    async def keys() -> list[str]:
        return ["mt5_password"]

    @app.put("/keys/{name}")
    async def put_key(name: str) -> dict[str, str]:
        return {"wrote": name}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    install_auth(app, AuthConfig(password_hash=hash_password(PASSWORD),
                                 session_secret=SECRET), surface="test")
    return app


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with_auth()), base_url="http://ui"
    )


class TestFailClosed:
    def test_no_password_configured_refuses_to_start(self) -> None:
        """NOT 'serve openly and log a warning'. The warning scrolls past once;
        the open write endpoint stays open."""
        with pytest.raises(AuthError, match="REFUSES TO START"):
            build_auth({}.get)

    def test_the_refusal_names_the_fix(self) -> None:
        with pytest.raises(AuthError, match="set-ui-password"):
            build_auth({}.get)

    def test_a_missing_session_secret_also_refuses(self) -> None:
        with pytest.raises(AuthError, match="SESSION_SECRET"):
            build_auth({"DANOS_UI_PASSWORD_HASH": hash_password(PASSWORD)}.get)

    def test_a_short_session_secret_is_refused(self) -> None:
        """A forgeable signing key bypasses the password entirely."""
        with pytest.raises(AuthError, match="32 characters"):
            AuthConfig(password_hash=hash_password(PASSWORD), session_secret="short")


class TestDenyByDefault:
    async def test_the_index_needs_a_session(self) -> None:
        async with client() as c:
            assert (await c.get("/")).status_code == 401

    async def test_a_route_nobody_thought_about_is_still_guarded(self) -> None:
        """The gate covers every path and subtracts an allowlist, so a route
        added later is protected without anyone remembering to protect it."""
        async with client() as c:
            assert (await c.get("/keys")).status_code == 401
            assert (await c.put("/keys/mt5_password")).status_code == 401

    async def test_health_is_the_deliberate_exception(self) -> None:
        async with client() as c:
            resp = await c.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    async def test_a_browser_is_redirected_and_a_script_gets_401(self) -> None:
        """Guessing wrong sends JSON to a human or a login page to a script."""
        async with client() as c:
            browser = await c.get("/", headers={"Accept": "text/html"})
            script = await c.get("/", headers={"Accept": "application/json"})
        assert browser.status_code == 303
        assert browser.headers["location"] == "/login"
        assert script.status_code == 401


class TestLogin:
    async def test_the_right_password_issues_a_session(self) -> None:
        async with client() as c:
            resp = await c.post("/login", data={"password": PASSWORD})
        assert resp.status_code == 303
        assert "danos_session" in resp.cookies

    async def test_the_cookie_is_httponly_and_samesite_strict(self) -> None:
        """HttpOnly so XSS cannot read it; SameSite=Strict so a cross-site form
        cannot POST to /keys with the operator's session attached."""
        async with client() as c:
            resp = await c.post("/login", data={"password": PASSWORD})
        header = resp.headers["set-cookie"].lower()
        assert "httponly" in header
        assert "samesite=strict" in header

    async def test_a_session_then_opens_the_guarded_routes(self) -> None:
        async with client() as c:
            await c.post("/login", data={"password": PASSWORD})
            assert (await c.get("/")).status_code == 200

    async def test_the_wrong_password_is_refused(self) -> None:
        async with client() as c:
            resp = await c.post("/login", data={"password": "nope"})
        assert resp.status_code == 401
        assert "danos_session" not in resp.cookies

    async def test_every_failure_reads_the_same(self) -> None:
        """Distinguishing "no such user" from "wrong password" tells an
        attacker which half they got right. There is only one message."""
        async with client() as c:
            empty = await c.post("/login", data={"password": ""})
            wrong = await c.post("/login", data={"password": "nope"})
        assert "Incorrect password." in empty.text
        assert "Incorrect password." in wrong.text

    async def test_the_password_is_never_echoed(self) -> None:
        async with client() as c:
            resp = await c.post("/login", data={"password": "hunter2-guess"})
        assert "hunter2-guess" not in resp.text

    async def test_logout_clears_the_session(self) -> None:
        async with client() as c:
            await c.post("/login", data={"password": PASSWORD})
            assert (await c.get("/")).status_code == 200
            await c.post("/logout")
            assert (await c.get("/")).status_code == 401


class TestThrottle:
    async def test_repeated_failures_lock_out(self) -> None:
        """A password that survives one guess must survive ten thousand, on a
        service whose point is being reachable from a phone."""
        async with client() as c:
            for _ in range(5):
                await c.post("/login", data={"password": "nope"})
            locked = await c.post("/login", data={"password": "nope"})
        assert locked.status_code == 429
        assert "Too many attempts" in locked.text

    async def test_the_lockout_holds_even_for_the_right_password(self) -> None:
        """Otherwise an attacker learns they found it by the response changing."""
        async with client() as c:
            for _ in range(5):
                await c.post("/login", data={"password": "nope"})
            resp = await c.post("/login", data={"password": PASSWORD})
        assert resp.status_code == 429

    def test_a_success_clears_the_counter(self) -> None:
        """A human who fat-fingers twice should not stay one mistake from a
        lockout for five minutes."""
        t = LoginThrottle()
        t.record_failure("1.2.3.4")
        t.record_failure("1.2.3.4")
        t.clear("1.2.3.4")
        assert t.locked("1.2.3.4") == 0.0

    def test_the_window_expires(self) -> None:
        t = LoginThrottle(max_attempts=2, lockout_seconds=60)
        for _ in range(2):
            t.record_failure("1.2.3.4", now=0.0)
        assert t.locked("1.2.3.4", now=10.0) > 0
        assert t.locked("1.2.3.4", now=120.0) == 0.0


class TestPasswordHashing:
    def test_the_hash_contains_no_part_of_the_password(self) -> None:
        stored = hash_password(PASSWORD)
        assert PASSWORD not in stored
        for i in range(len(PASSWORD) - 3):
            assert PASSWORD[i : i + 4] not in stored

    def test_the_same_password_hashes_differently_each_time(self) -> None:
        """A fresh salt per hash, so two operators with the same password do
        not have the same stored value."""
        assert hash_password(PASSWORD) != hash_password(PASSWORD)

    def test_both_hashes_still_verify(self) -> None:
        for _ in range(2):
            assert verify_password(PASSWORD, hash_password(PASSWORD))

    def test_a_short_password_is_refused(self) -> None:
        """A length floor, not a character-class rule: 'Password1!' satisfies
        every symbol requirement and is worthless."""
        with pytest.raises(AuthError, match="at least"):
            hash_password("short")

    def test_a_malformed_stored_hash_fails_rather_than_raising(self) -> None:
        """It must not become an exception a caller might handle as 'auth
        unavailable, let them through'."""
        assert verify_password(PASSWORD, "garbage") is False
        assert verify_password(PASSWORD, "") is False
        assert verify_password(PASSWORD, "bcrypt:x:y") is False

    def test_the_hash_survives_docker_compose_interpolation(self) -> None:
        """Compose interpolates `$` in .env values. A `$`-separated hash
        arrived in the container 17 characters shorter and silently
        unverifiable - the login just said "Incorrect password"."""
        stored = hash_password(PASSWORD)
        assert "$" not in stored
        # base64url only, so no `+` or `/` to confuse URLs or shells either.
        assert "+" not in stored
        assert "/" not in stored


class TestSessionTokens:
    def test_a_valid_token_verifies(self) -> None:
        assert verify_session(issue_session(SECRET), SECRET)

    def test_a_token_signed_with_another_secret_is_refused(self) -> None:
        assert not verify_session(issue_session("b" * 48), SECRET)

    def test_a_tampered_payload_is_refused(self) -> None:
        token = issue_session(SECRET)
        body, sig = token.split(".")
        assert not verify_session(f"{body}x.{sig}", SECRET)

    def test_expiry_is_inside_the_signature_not_just_the_cookie(self) -> None:
        """A cookie's Max-Age is a hint the browser may honour. The server
        checks a signed expiry on every request."""
        token = issue_session(SECRET, ttl_seconds=10)
        assert verify_session(token, SECRET, now=0)
        assert not verify_session(token, SECRET, now=10**12)

    def test_garbage_is_refused_without_raising(self) -> None:
        for junk in ("", "no-dot", "a.b.c", "...", "x" * 500):
            assert verify_session(junk, SECRET) is False
