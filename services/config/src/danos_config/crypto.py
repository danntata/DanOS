"""Vault encryption. libsodium secretbox, master key from a keyfile outside the container.

    /etc/danos/master.key   root:root 0600, mounted read-only
              │
              ▼
      ┌───────────────┐
      │ SecretStore   │  XSalsa20-Poly1305, per-secret random nonce
      │  put(name,v)  │  ── encrypt ──► store/<name>.sealed
      │  get(name)    │  ── decrypt ──► plaintext (INTERNAL CALLERS ONLY)
      │  fingerprint  │  ── HMAC-derived short id. NEVER characters of the value.
      └───────────────┘

WHAT THIS PROTECTS AGAINST: a leaked container image, a stolen database backup,
a container escape, an accidental `git add .`.

WHAT IT DOES NOT PROTECT AGAINST: someone with root on the VPS. The lock and the
key are in the same building, which is the price of unattended restart after a
3am reboot with open positions. This tradeoff is deliberate and documented in
the PRD and README; encryption that oversells itself is worse than none.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
from pathlib import Path

from nacl import secret, utils
from nacl.exceptions import CryptoError

MASTER_KEY_ENV = "DANOS_MASTER_KEY_FILE"
DEFAULT_MASTER_KEY_PATH = "/etc/danos/master.key"
KEY_BYTES = secret.SecretBox.KEY_SIZE  # 32


class VaultLockedError(RuntimeError):
    """The master key is missing or unreadable. The service must FAIL CLOSED."""


class VaultCorruptError(RuntimeError):
    """A sealed blob would not decrypt. Never guess, never fall back to plaintext."""


def generate_master_key(path: Path) -> None:
    """Create a new 32-byte master key at `path` with 0600 permissions.

    Refuses to overwrite. Losing this key means every stored secret is
    unrecoverable and must be reissued at the provider - which is the correct
    failure mode, but not one to trigger by accident.
    """
    if path.exists():
        msg = f"{path} already exists; refusing to overwrite an existing master key"
        raise FileExistsError(msg)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = utils.random(KEY_BYTES)
    # Create with 0600 from the outset - never write then chmod, that leaves a window.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)


def load_master_key(path: Path | None = None) -> bytes:
    key_path = path or Path(os.environ.get(MASTER_KEY_ENV, DEFAULT_MASTER_KEY_PATH))
    if not key_path.exists():
        msg = (
            f"Master key not found at {key_path}. The vault cannot unlock and DanOS "
            f"will not start. Generate one with: danos-vault init-key"
        )
        raise VaultLockedError(msg)

    mode = key_path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        msg = (
            f"Master key at {key_path} is group- or world-accessible "
            f"(mode {oct(mode & 0o777)}). Refusing to load. Fix with: chmod 600 {key_path}"
        )
        raise VaultLockedError(msg)

    key = key_path.read_bytes()
    if len(key) != KEY_BYTES:
        msg = f"Master key at {key_path} is {len(key)} bytes, expected {KEY_BYTES}"
        raise VaultLockedError(msg)
    return key


class SecretStore:
    """Encrypted secret storage. One sealed file per secret."""

    def __init__(self, store_dir: Path, master_key: bytes) -> None:
        if len(master_key) != KEY_BYTES:
            msg = f"master key must be {KEY_BYTES} bytes"
            raise ValueError(msg)
        self._box = secret.SecretBox(master_key)
        # Kept for fingerprinting. Never written anywhere; the sealed files
        # are the only thing that touches disk.
        self._master_key = master_key
        self._dir = store_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._enforce_store_permissions()

    def _enforce_store_permissions(self) -> None:
        """Want 0700. If we cannot set it, VERIFY it rather than assume it.

        Only the owner (or root) may chmod, so a bind-mounted or volume-backed
        directory created by someone else will refuse. Silently ignoring that
        would leave the sealed store group- or world-readable. Encryption still
        protects the contents, but a readable store leaks which keys exist and
        when they changed, so this fails closed instead.

        OSError, NOT PermissionError. A READ-ONLY MOUNT raises EROFS, which is
        an OSError and not a PermissionError, so it sailed past this handler
        and crashed the process at import. Every consumer that mounts the vault
        `:ro` - which is every consumer that only reads secrets, and is the
        RIGHT way to mount it - could not start at all. The runner crash-looped
        on `Read-only file system: '/data/vault'`.

        A read-only mount is a stronger guarantee than a chmod, not a weaker
        one: nothing in the container can loosen the mode however it is set.
        So the verification path below is exactly the right response to it.
        """
        try:
            os.chmod(self._dir, 0o700)
            return
        except OSError:
            pass

        mode = self._dir.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            msg = (
                f"Secret store {self._dir} is mode {oct(mode & 0o777)} and this process "
                f"cannot chmod it (not the owner). Refusing to start. Fix on the host: "
                f"chown -R $(id -u):$(id -g) {self._dir} && chmod 700 {self._dir}"
            )
            raise VaultLockedError(msg)

    def _path(self, name: str) -> Path:
        safe = "".join(c for c in name if c.isalnum() or c in "._-")
        if safe != name or not safe:
            msg = f"invalid secret name: {name!r}"
            raise ValueError(msg)
        return self._dir / f"{safe}.sealed"

    def put(self, name: str, value: str) -> None:
        if not value:
            msg = "refusing to store an empty secret"
            raise ValueError(msg)
        sealed = self._box.encrypt(value.encode())
        path = self._path(name)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(sealed)
        tmp.replace(path)  # atomic

    def get(self, name: str) -> str | None:
        """Decrypt. INTERNAL CALLERS ONLY - never expose this over HTTP.

        There is deliberately no read endpoint in the API. A reveal button turns
        one compromised session into total credential loss.
        """
        path = self._path(name)
        if not path.exists():
            return None
        try:
            return self._box.decrypt(path.read_bytes()).decode()
        except CryptoError as exc:
            msg = (
                f"Sealed secret {name!r} failed to decrypt. Either the master key "
                f"changed or the store is corrupt. Not falling back."
            )
            raise VaultCorruptError(msg) from exc

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if not path.exists():
            return False
        path.unlink()
        return True

    def has(self, name: str) -> bool:
        return self._path(name).exists()

    def names(self) -> list[str]:
        return sorted(p.stem for p in self._dir.glob("*.sealed"))

    def fingerprint(self, name: str) -> str | None:
        """A DERIVED short id, not characters of the secret.

        This used to return the last 4 characters. For a 40-character API key
        that is a standard identification convention and harmless. For a
        PASSWORD it is not: a password is not an identifier, and four of about
        twelve characters is a meaningful fraction of the search space handed
        to anyone who sees the screen or a screenshot of it.

        An HMAC over the master key answers the same questions - "is this the
        key I just set?", "did this change?" - and discloses nothing. It cannot
        be brute-forced back to the value the way a plain hash of a low-entropy
        password could, because an attacker would need the master key, and if
        they have that the fingerprint is the least of it.
        """
        value = self.get(name)
        if value is None:
            return None
        return hmac.new(self._master_key, value.encode(), hashlib.sha256).hexdigest()[:6]
