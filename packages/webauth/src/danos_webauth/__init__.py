"""Session auth for the operator surfaces.

ONE OPERATOR, TWO PAGES, AND ONE OF THEM WRITES BROKER CREDENTIALS. That is
the whole threat model, and it rules out most of the usual answers: there are
no users to manage, no roles to assign, and no identity provider worth running
for a desk of one.

    login  ──password──►  scrypt verify  ──►  signed, expiring cookie
                                │
                                └─ wrong? constant-time reject, rate limited

FAIL CLOSED IS THE POINT. With no password configured this REFUSES TO SERVE
rather than serving openly. The opposite default - "no password set, so let
everyone in" - is how an internal tool ends up on a tailnet with a write
endpoint for broker credentials, and it always looks like a sensible
convenience until the day it is not.

The password is stored as an scrypt HASH, never plaintext, in the same .env
that holds the database passwords. Verification is constant-time. The session
cookie is HMAC-signed with a separate secret and carries its own expiry, so a
stolen cookie dies on its own and forging one requires the signing key.

WHAT THIS IS NOT. It is not multi-user, not OAuth, and not a permission
system. If DanOS ever has a second operator, this gets replaced rather than
extended - bolting roles onto a shared password is how you get a system that
looks like it has access control and does not.
"""

from __future__ import annotations

from danos_webauth.session import (
    AuthConfig,
    AuthError,
    LoginThrottle,
    build_auth,
    hash_password,
    issue_session,
    verify_password,
    verify_session,
)

__version__ = "0.1.0"

__all__ = [
    "AuthConfig",
    "AuthError",
    "LoginThrottle",
    "build_auth",
    "hash_password",
    "issue_session",
    "verify_password",
    "verify_session",
]
