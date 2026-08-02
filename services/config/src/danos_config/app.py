"""The vault HTTP API.

    ┌─ SETTINGS ▸ KEYS ───────────────────────────────────────┐
    │ IC Markets MT5 · password   ••••••••   ● VALID          │
    │   required by: desk, mt5-bridge         [ Replace ]     │
    └─────────────────────────────────────────────────────────┘

DESIGN RULE, NON-NEGOTIABLE: there is NO endpoint that returns a stored secret.
Not for admins, not for debugging, not behind a flag. A reveal button turns one
compromised session into total credential loss. Secrets can be REPLACED, never
read back. If you have lost a key, reissue it at the provider.

Search this file for a GET that returns a value and you will not find one. That
absence is a feature, and `test_no_endpoint_returns_a_secret_value` enforces it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from danos_contracts.control import ControlAction, ControlCommand
from danos_contracts.enums import ExecutionMode
from danos_webauth import build_auth
from danos_webauth.middleware import install_auth
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from danos_config import redaction
from danos_config.admin_page import render_admin_page
from danos_config.control_store import PostgresControlQueue
from danos_config.crypto import SecretStore, VaultLockedError, load_master_key
from danos_config.page import render_vault_page
from danos_config.registry import (
    REGISTRY,
    KeyGroup,
    blocking_services,
    env_var_name,
    keys_for_container,
    registry_fingerprint,
    secret_names,
    spec,
)
from danos_config.validators import ValidationResult, validate_key

log = logging.getLogger("danos.config")

STORE_DIR = Path("/data/vault")
RUNTIME_ENV = Path("/data/runtime/danos.env")


class KeyStatus(BaseModel):
    """What the UI gets. Note the absence of a `value` field."""

    name: str
    group: KeyGroup
    label: str
    is_set: bool
    fingerprint: str | None = Field(
        default=None,
        description="HMAC-derived short id. Identifies a key without disclosing it.",
    )
    status: str = Field(description="valid | invalid | untested | optional | not_set")
    required_by: list[str]
    optional: bool
    dormant_capability: str | None = None
    help_url: str | None = None
    last_changed: datetime | None = None


class SetKeyRequest(BaseModel):
    value: str = Field(min_length=1)


class Readiness(BaseModel):
    ready: bool
    missing_required: list[str]
    blocked_services: dict[str, list[str]]
    dormant_capabilities: list[str]


class VaultState:
    def __init__(self, store_dir: Path = STORE_DIR) -> None:
        self.store = SecretStore(store_dir, load_master_key())
        self.validation: dict[str, ValidationResult] = {}
        self.changed_at: dict[str, datetime] = {}
        self._reload_redaction()

    def _reload_redaction(self) -> None:
        """Re-track every stored secret so the log filter can scrub it."""
        redaction.SECRETS.clear()
        for name in secret_names():
            if self.store.has(name):
                redaction.SECRETS.track(self.store.get(name))


_state: VaultState | None = None


def get_state() -> VaultState:
    if _state is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Vault is locked. Master key missing or unreadable.",
        )
    return _state


StateDep = Annotated[VaultState, Depends(get_state)]


async def _revalidate_cohort(changed: object, state: VaultState) -> None:
    """Re-run validation for every key sharing an interdependent validator.

    Only MT5 is a cohort today. Keeping this generic over `validator` rather
    than special-casing the three MT5 names means the next interdependent set
    gets correct behaviour for free instead of repeating the bug.
    """
    from danos_config.registry import REGISTRY, ValidatorKind

    kind = getattr(changed, "validator", None)
    if kind is not ValidatorKind.MT5_LOGIN:
        return

    for peer in REGISTRY:
        if peer.validator is not kind or not state.store.has(peer.name):
            continue
        value = state.store.get(peer.name)
        if value is None:
            continue
        state.validation[peer.name] = await validate_key(peer, value, state.store)


class ControlRequest(BaseModel):
    """What the admin page posts. Deliberately not a ControlCommand.

    `requested_by` and `reason` are required with no default. A default of
    "operator" would make the command log unable to answer the only question
    it exists to answer.
    """

    action: ControlAction
    requested_by: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=500)
    target_mode: ExecutionMode | None = None
    # What the HUMAN ticked. Never derived from the assessment - see the
    # module docstring of danos_config.admin_page.
    acknowledged: list[str] = Field(default_factory=list, max_length=8)


def create_app(store_dir: Path = STORE_DIR, control: Any = None) -> FastAPI:
    resolved: dict[str, Any] = {"control": control}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        global _state  # noqa: PLW0603
        redaction.install(logging.getLogger())
        try:
            _state = VaultState(store_dir)
        except VaultLockedError:
            # FAIL CLOSED. The service starts so it can report WHY it is locked,
            # but every endpoint returns 503 until the master key is present.
            log.exception("vault locked at startup")
            _state = None

        if resolved["control"] is None:
            dsn = os.environ.get("DANOS_ADMIN_DSN", "")
            if dsn:
                import asyncpg

                # The danos_admin role: INSERT on control_commands, SELECT on
                # the desk's own assessment, and nothing else. Not the full
                # `danos` credential this container used to carry and never use.
                pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
                resolved["control"] = PostgresControlQueue(pool)
            else:
                # NOT a fake queue. An admin page whose buttons silently go
                # nowhere is worse than one that says it cannot reach the desk.
                log.warning("DANOS_ADMIN_DSN unset; the admin page will report NO CHANNEL")

        yield
        _state = None
        redaction.SECRETS.clear()

    app = FastAPI(title="DanOS config", version="0.1.0", lifespan=lifespan)

    # AUTH FIRST, before any route is registered. The gate denies every path
    # and subtracts a short allowlist, so a route added below is protected
    # without anyone remembering to protect it. With no password configured
    # build_auth RAISES - this surface writes broker credentials and must never
    # be served openly.
    install_auth(app, build_auth(), surface="Vault")

    def _control() -> Any:
        queue = resolved["control"]
        if queue is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    "no control channel: DANOS_ADMIN_DSN is unset, so this page "
                    "cannot reach the desk. Nothing was filed."
                ),
            )
        return queue

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page() -> HTMLResponse:
        return HTMLResponse(render_admin_page())

    @app.get("/api/control")
    async def control_state() -> dict[str, Any]:
        queue = _control()
        return {
            "assessment": await queue.assessment(),
            "commands": await queue.recent(),
        }

    @app.post("/api/control", status_code=status.HTTP_202_ACCEPTED)
    async def file_command(request: ControlRequest) -> dict[str, Any]:
        """202 ACCEPTED, NOT 200 OK.

        The command has been filed, not applied. The desk claims it, re-checks
        anything that moves toward risk, and may refuse it - so a 200 here
        would be the web tier reporting an outcome it does not know.
        """
        queue = _control()
        try:
            command = ControlCommand(
                action=request.action,
                requested_by=request.requested_by,
                reason=request.reason,
                target_mode=request.target_mode,
                acknowledged=tuple(request.acknowledged),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        command_id = await queue.enqueue(command)
        return {"id": command_id, "status": "pending"}

    @app.get("/", response_class=HTMLResponse)
    async def vault_page() -> HTMLResponse:
        """The one pane for every key.

        WRITE-ONLY: it renders from /keys, which has no value field, so the
        page cannot display a secret. That is structural, not a policy the UI
        chooses to honour.
        """
        return HTMLResponse(render_vault_page())

    @app.get("/health")
    def health() -> dict[str, Any]:
        locked = _state is None
        return {
            "service": "config",
            "state": "halted" if locked else "ok",
            "vault_locked": locked,
            "secrets_tracked_for_redaction": len(redaction.SECRETS),
            # Fingerprint of the key catalogue this PROCESS is running.
            # healthcheck.sh compares it against the source on disk, so a
            # container serving stale code after a failed rebuild is visible
            # rather than silently answering with last week's registry.
            "registry_fingerprint": registry_fingerprint(),
        }

    @app.get("/keys", response_model=list[KeyStatus])
    def list_keys(state: StateDep) -> list[KeyStatus]:
        """List every key with its status. NEVER its value."""
        out: list[KeyStatus] = []
        for s in REGISTRY:
            is_set = state.store.has(s.name)
            result = state.validation.get(s.name)
            if not is_set:
                st = "optional" if s.optional else "not_set"
            elif result is None or not result.tested:
                # "we did not check" must never render as "valid".
                st = "untested"
            else:
                st = "valid" if result.ok else "invalid"
            out.append(
                KeyStatus(
                    name=s.name,
                    group=s.group,
                    label=s.label,
                    is_set=is_set,
                    fingerprint=state.store.fingerprint(s.name) if is_set else None,
                    status=st,
                    required_by=list(s.required_by),
                    optional=s.optional,
                    dormant_capability=s.dormant_capability if not is_set else None,
                    help_url=s.help_url,
                    last_changed=state.changed_at.get(s.name),
                )
            )
        return out

    @app.put("/keys/{name}", response_model=KeyStatus)
    async def set_key(name: str, body: SetKeyRequest, state: StateDep) -> KeyStatus:
        """Set or replace a key, then immediately prove it works."""
        try:
            s = spec(name)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown key {name!r}") from exc

        existed = state.store.has(name)
        if existed and s.secret:
            redaction.SECRETS.untrack(state.store.get(name))

        state.store.put(name, body.value)
        if s.secret:
            redaction.SECRETS.track(body.value)
        state.changed_at[name] = datetime.now(UTC)

        result = await validate_key(s, body.value, state.store)
        state.validation[name] = result

        # Some keys are only meaningful as a SET. MT5 needs login + password +
        # server before anything about it can be judged, so saving the third one
        # must refresh the verdict on the first two - otherwise they sit at
        # "invalid" from when the set was incomplete and stay there, which reads
        # as a broken credential when nothing is wrong.
        await _revalidate_cohort(s, state)

        # Audit: name, group, action, validity. NEVER the value.
        log.info(
            "vault key %s: %s (valid=%s)",
            name,
            "replaced" if existed else "set",
            result.ok,
        )

        return next(k for k in list_keys(state) if k.name == name)

    @app.delete("/keys/{name}", status_code=status.HTTP_204_NO_CONTENT)
    def clear_key(name: str, state: StateDep) -> None:
        try:
            s = spec(name)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown key {name!r}") from exc
        if s.secret:
            redaction.SECRETS.untrack(state.store.get(name))
        state.store.delete(name)
        state.validation.pop(name, None)
        state.changed_at.pop(name, None)
        log.info("vault key %s: cleared", name)

    @app.get("/readiness", response_model=Readiness)
    def readiness(state: StateDep) -> Readiness:
        """What is blocked right now, and what capability is merely dormant."""
        missing = {s.name for s in REGISTRY if not state.store.has(s.name)}
        missing_required = sorted(n for n in missing if not spec(n).optional)
        dormant = [
            s.dormant_capability
            for s in REGISTRY
            if s.name in missing and s.optional and s.dormant_capability
        ]
        return Readiness(
            ready=not missing_required,
            missing_required=missing_required,
            blocked_services=blocking_services(missing),
            dormant_capabilities=dormant,
        )

    @app.post("/env/generate")
    def generate_env(state: StateDep, path: Path = RUNTIME_ENV) -> dict[str, Any]:
        """Write the runtime env file services read at boot. chmod 600, gitignored."""
        import os

        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for s in REGISTRY:
            value = state.store.get(s.name)
            if value is not None:
                lines.append(f"{env_var_name(s.name)}={value}")
        body = "\n".join(lines) + "\n"

        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        tmp.replace(path)

        return {"written": str(path), "keys": len(lines), "mode": "0600"}

    @app.post("/env/generate/{service}")
    def generate_container_env(service: str, state: StateDep) -> dict[str, Any]:
        """A NARROW env file for one third-party container.

        Written under the UPSTREAM's own variable names - OpenBB wants
        FMP_API_KEY, not DANOS_OPENBB_NEWS_API_KEY - and containing only the
        keys that name this service as their consumer.

        The alternative is `env_file` on the whole runtime env, which hands the
        most internet-exposed process in the compose file every secret DanOS
        holds. A container gets what it needs and nothing else, for the same
        reason the MCP role has SELECT on nine tables rather than all of them.
        """
        import os

        specs = keys_for_container(service)
        if not specs:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"no registry key names {service!r} as its consumer. This is "
                    f"not an empty file - nothing asked for one."
                ),
            )

        path = RUNTIME_ENV.parent / f"{service}.env"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"{s.env_alias or env_var_name(s.name)}={value}"
            for s in specs
            if (value := state.store.get(s.name)) is not None
        ]
        body = "\n".join(lines) + "\n"

        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        tmp.replace(path)

        return {"written": str(path), "service": service, "keys": len(lines)}

    return app


app = create_app()
