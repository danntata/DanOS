"""The gate itself: one middleware, mounted by both surfaces.

DENY BY DEFAULT. The middleware guards EVERY path and then subtracts a short,
explicit allowlist (the login page, its POST, and the health endpoint). The
inverse - guard a list of protected paths - fails open the moment someone adds
a route and forgets, which is exactly how `/openapi.json` ended up
unauthenticated on the MT5 bridge.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from danos_webauth.login_page import render_login
from danos_webauth.session import (
    AuthConfig,
    LoginThrottle,
    issue_session,
    verify_password,
    verify_session,
)

log = logging.getLogger("danos.webauth")

# The ONLY unauthenticated paths. Health is here so container orchestration can
# probe without a credential; it deliberately reveals nothing but liveness.
PUBLIC_PATHS = frozenset({"/login", "/health"})


def _source(request: Request) -> str:
    """Throttle key. The peer address, NOT X-Forwarded-For.

    A forwarded header is attacker-controlled unless a trusted proxy sets it,
    and DanOS has no proxy - so honouring it would let one client rotate the
    header and never be throttled at all.
    """
    return request.client.host if request.client else "unknown"


def install_auth(app: FastAPI, config: AuthConfig, *, surface: str) -> None:
    """Mount the gate and the login routes on an existing app."""
    throttle = LoginThrottle()

    @app.middleware("http")
    async def gate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path in PUBLIC_PATHS:
            return await call_next(request)

        token = request.cookies.get(config.cookie_name, "")
        if verify_session(token, config.session_secret):
            return await call_next(request)

        # An API caller wants a status it can branch on; a browser wants the
        # login page. Guessing wrong sends JSON to a human or HTML to a script.
        wants_html = "text/html" in request.headers.get("accept", "")
        if wants_html:
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"detail": "authentication required"}, status_code=401)

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request) -> HTMLResponse:
        # Already signed in? Do not make someone log in twice to reach a page
        # they can already see.
        if verify_session(request.cookies.get(config.cookie_name, ""), config.session_secret):
            return HTMLResponse(status_code=303, headers={"Location": "/"}, content="")
        return HTMLResponse(render_login(surface=surface))

    @app.post("/login")
    async def login_submit(request: Request, password: str = Form(default="")) -> Response:
        source = _source(request)

        remaining = throttle.locked(source)
        if remaining > 0:
            log.warning("login locked out for %s (%.0fs left)", source, remaining)
            return HTMLResponse(
                render_login(
                    surface=surface,
                    error=f"Too many attempts. Try again in {int(remaining)}s.",
                ),
                status_code=429,
            )

        if not verify_password(password, config.password_hash):
            throttle.record_failure(source)
            log.warning("failed login from %s", source)
            # One message for every failure. Distinguishing "wrong password"
            # from anything else tells an attacker which half they got right.
            return HTMLResponse(
                render_login(surface=surface, error="Incorrect password."),
                status_code=401,
            )

        throttle.clear(source)
        log.info("login from %s", source)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            config.cookie_name,
            issue_session(config.session_secret, ttl_seconds=config.ttl_seconds),
            max_age=config.ttl_seconds,
            httponly=True,  # JavaScript cannot read it, so XSS cannot steal it
            samesite="strict",  # not sent cross-site, so no CSRF on the writes
            secure=config.secure_cookie,
            path="/",
        )
        return response

    @app.post("/logout")
    async def logout() -> Response:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(config.cookie_name, path="/")
        return response


def constant_time_equal(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())
