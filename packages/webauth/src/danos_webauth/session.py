"""Password hashing, session signing, and the throttle in front of both."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field

log = logging.getLogger("danos.webauth")

# scrypt parameters. n=2**15 costs roughly 100ms per attempt on a modern CPU,
# which is invisible to a human logging in once a day and ruinous to anyone
# working through a wordlist.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32
# scrypt needs 128 * n * r bytes ~= 33MB at these parameters, and OpenSSL's
# default cap is exactly 32MB - so the library raises "memory limit exceeded"
# rather than being slow. Raised deliberately rather than weakening n, because
# n IS the cost that makes a wordlist expensive.
SCRYPT_MAXMEM = 96 * 1024 * 1024

DEFAULT_SESSION_SECONDS = 12 * 3600

# Login attempts before the throttle bites, and how long it holds. Deliberately
# generous for a human and hostile to a script.
MAX_ATTEMPTS = 5
LOCKOUT_SECONDS = 300

MIN_PASSWORD_LENGTH = 12


class AuthError(RuntimeError):
    """Refused. The message is deliberately vague to the caller."""


def hash_password(password: str) -> str:
    """scrypt with a fresh salt. Returns `scrypt:n:r:p:salt:hash`, base64URL.

    COLON-SEPARATED AND URL-SAFE BASE64, DELIBERATELY. The conventional format
    is `$scrypt$n$...`, and every one of those characters is hostile here:
    Docker Compose interpolates `$` in .env values, so a hash written as
    `scrypt$32768$8$1$...` arrived inside the container with `$32768`, `$8` and
    `$1` substituted away - 17 characters shorter and silently unverifiable.
    Standard base64 also emits `+` and `/`, which are awkward in URLs and shell.
    None of that is worth inheriting for a format nothing else reads.

    A LENGTH FLOOR, NOT A CHARACTER-CLASS RULE. Requiring a symbol and a digit
    produces `Password1!` and a sense of having done something; length is what
    actually costs an attacker, and this password guards a page that writes
    broker credentials.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        msg = f"password must be at least {MIN_PASSWORD_LENGTH} characters"
        raise AuthError(msg)

    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=KEY_BYTES,
        maxmem=SCRYPT_MAXMEM,
    )
    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{b64(salt)}:{b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time. Never raises on a malformed hash - returns False.

    A malformed stored hash must not become an exception the caller might
    handle as "auth unavailable, let them through". It is simply a failure.
    """
    def unb64(s: str) -> bytes:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split(":")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=unb64(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=KEY_BYTES,
            maxmem=SCRYPT_MAXMEM,
        )
    except Exception:  # noqa: BLE001 - any parse failure is a failed login
        log.warning("stored password hash is malformed; refusing")
        return False
    return hmac.compare_digest(digest, unb64(hash_b64))


def issue_session(secret: str, *, ttl_seconds: int = DEFAULT_SESSION_SECONDS) -> str:
    """A signed, self-expiring token: `payload.signature`, both base64url.

    The expiry lives INSIDE the signed payload rather than only in the cookie's
    Max-Age. A cookie's expiry is a hint the browser may honour; a signed one is
    checked by the server on every request.
    """
    payload = {"exp": int(time.time()) + ttl_seconds, "jti": secrets.token_hex(8)}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=")
    sig = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return f"{body.decode()}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def verify_session(token: str, secret: str, *, now: float | None = None) -> bool:
    """Signature first, THEN expiry. Never raises."""
    try:
        body_s, sig_s = token.split(".")
        body = body_s.encode()
        expected = hmac.new(secret.encode(), body, hashlib.sha256).digest()
        given = base64.urlsafe_b64decode(sig_s + "=" * (-len(sig_s) % 4))
        # Signature BEFORE parsing the payload: an unsigned token's contents
        # are attacker-controlled and must not be trusted enough to json.loads.
        if not hmac.compare_digest(expected, given):
            return False
        payload = json.loads(base64.urlsafe_b64decode(body + b"=" * (-len(body) % 4)))
    except Exception:  # noqa: BLE001 - a malformed token is simply invalid
        return False
    return float(payload.get("exp", 0)) > (now if now is not None else time.time())


@dataclass
class LoginThrottle:
    """Per-source attempt limiter.

    Not a full rate limiter and not trying to be. It exists so a password that
    survives one guess also survives ten thousand, on a service whose whole
    point is that it is reachable from a phone over Tailscale.
    """

    max_attempts: int = MAX_ATTEMPTS
    lockout_seconds: int = LOCKOUT_SECONDS
    _failures: dict[str, list[float]] = field(default_factory=dict)

    def locked(self, source: str, *, now: float | None = None) -> float:
        """Seconds remaining, or 0.0 if not locked."""
        t = now if now is not None else time.monotonic()
        recent = [f for f in self._failures.get(source, []) if t - f < self.lockout_seconds]
        self._failures[source] = recent
        if len(recent) < self.max_attempts:
            return 0.0
        return self.lockout_seconds - (t - recent[0])

    def record_failure(self, source: str, *, now: float | None = None) -> None:
        t = now if now is not None else time.monotonic()
        self._failures.setdefault(source, []).append(t)

    def clear(self, source: str) -> None:
        """On success. A legitimate operator who fat-fingered twice should not
        stay one mistake from a lockout for the next five minutes."""
        self._failures.pop(source, None)


@dataclass(frozen=True, slots=True)
class AuthConfig:
    password_hash: str
    session_secret: str
    ttl_seconds: int = DEFAULT_SESSION_SECONDS
    cookie_name: str = "danos_session"
    secure_cookie: bool = False

    def __post_init__(self) -> None:
        if not self.password_hash.strip():
            msg = "password_hash is required"
            raise AuthError(msg)
        if len(self.session_secret) < 32:
            # A short signing secret is forgeable, and forging the cookie
            # bypasses the password entirely.
            msg = "session_secret must be at least 32 characters"
            raise AuthError(msg)


def build_auth(get_env: object = None) -> AuthConfig:
    """Read the config, or REFUSE TO SERVE.

    No password configured raises. The alternative - serving openly and logging
    a warning - means the surface that writes broker credentials is reachable
    by anything that can route to it, and the warning scrolls past once.
    """
    getter = os.environ.get if get_env is None else get_env
    password_hash = (getter("DANOS_UI_PASSWORD_HASH") or "").strip()  # type: ignore[operator]
    session_secret = (getter("DANOS_UI_SESSION_SECRET") or "").strip()  # type: ignore[operator]

    if not password_hash:
        msg = (
            "DANOS_UI_PASSWORD_HASH is not set, so this surface REFUSES TO START. "
            "It is not served openly: the vault page writes broker credentials. "
            "Run ./scripts/set-ui-password.sh to set one."
        )
        raise AuthError(msg)
    if not session_secret:
        msg = "DANOS_UI_SESSION_SECRET is not set. bootstrap.sh generates one."
        raise AuthError(msg)

    return AuthConfig(
        password_hash=password_hash,
        session_secret=session_secret,
        secure_cookie=(getter("DANOS_UI_SECURE_COOKIE") or "") == "1",  # type: ignore[operator]
    )
