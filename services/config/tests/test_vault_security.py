"""Vault security properties.

These are the tests that matter. The vault holds every credential the operator
owns, so each guarantee gets an explicit test rather than being assumed from
a code reading.
"""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path

import pytest
from danos_config import redaction
from danos_config.crypto import (
    KEY_BYTES,
    SecretStore,
    VaultCorruptError,
    VaultLockedError,
    generate_master_key,
    load_master_key,
)
from danos_config.registry import REGISTRY, blocking_services, env_var_name, secret_names
from nacl import utils


@pytest.fixture
def key_path(tmp_path: Path) -> Path:
    p = tmp_path / "master.key"
    generate_master_key(p)
    return p


@pytest.fixture
def store(tmp_path: Path, key_path: Path) -> SecretStore:
    return SecretStore(tmp_path / "vault", load_master_key(key_path))


class TestMasterKey:
    def test_generated_key_is_correct_length(self, key_path: Path) -> None:
        assert len(key_path.read_bytes()) == KEY_BYTES

    def test_generated_key_is_0600(self, key_path: Path) -> None:
        mode = key_path.stat().st_mode & 0o777
        assert mode == 0o600, f"master key is {oct(mode)}, must be 0600"

    def test_refuses_to_overwrite_existing_key(self, key_path: Path) -> None:
        # Overwriting makes every stored secret permanently unrecoverable.
        with pytest.raises(FileExistsError):
            generate_master_key(key_path)

    def test_missing_key_fails_closed(self, tmp_path: Path) -> None:
        with pytest.raises(VaultLockedError, match="not found"):
            load_master_key(tmp_path / "nope.key")

    def test_group_readable_key_is_refused(self, key_path: Path) -> None:
        key_path.chmod(0o640)
        with pytest.raises(VaultLockedError, match="accessible"):
            load_master_key(key_path)

    def test_world_readable_key_is_refused(self, key_path: Path) -> None:
        key_path.chmod(0o604)
        with pytest.raises(VaultLockedError, match="accessible"):
            load_master_key(key_path)

    def test_truncated_key_is_refused(self, tmp_path: Path) -> None:
        p = tmp_path / "short.key"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"tooshort")
        with pytest.raises(VaultLockedError, match="expected"):
            load_master_key(p)


class TestSecretStore:
    def test_round_trip(self, store: SecretStore) -> None:
        # danos:allow-secret - fabricated, and shaped like a real key ON PURPOSE
        fake_key = "sk-ant-secret-value-12345"  # danos:allow-secret
        store.put("anthropic_api_key", fake_key)
        assert store.get("anthropic_api_key") == fake_key

    def test_ciphertext_on_disk_does_not_contain_plaintext(
        self, store: SecretStore, tmp_path: Path
    ) -> None:
        # Shaped like the real thing so the ciphertext check is meaningful.
        secret_value = "sk-ant-VERY-SECRET-abcdef"  # danos:allow-secret
        store.put("anthropic_api_key", secret_value)
        blob = (tmp_path / "vault" / "anthropic_api_key.sealed").read_bytes()
        assert secret_value.encode() not in blob
        assert b"sk-ant" not in blob

    def test_store_dir_is_0700(self, store: SecretStore, tmp_path: Path) -> None:
        mode = (tmp_path / "vault").stat().st_mode & 0o777
        assert mode == 0o700

    def test_sealed_file_is_0600(self, store: SecretStore, tmp_path: Path) -> None:
        store.put("fred_api_key", "abcdef123456")
        mode = (tmp_path / "vault" / "fred_api_key.sealed").stat().st_mode & 0o777
        assert mode == 0o600

    def test_wrong_master_key_raises_not_returns_garbage(
        self, store: SecretStore, tmp_path: Path
    ) -> None:
        store.put("fred_api_key", "abcdef123456")
        other = SecretStore(tmp_path / "vault", utils.random(KEY_BYTES))
        with pytest.raises(VaultCorruptError, match="Not falling back"):
            other.get("fred_api_key")

    def test_missing_secret_returns_none(self, store: SecretStore) -> None:
        assert store.get("never_set") is None

    def test_empty_value_refused(self, store: SecretStore) -> None:
        with pytest.raises(ValueError, match="empty"):
            store.put("fred_api_key", "")

    def test_path_traversal_refused(self, store: SecretStore) -> None:
        with pytest.raises(ValueError, match="invalid secret name"):
            store.put("../../etc/passwd", "x")

    def test_the_fingerprint_contains_no_part_of_the_value(self, store: SecretStore) -> None:
        """It used to be the last four characters. Harmless for a 40-char API
        key, NOT harmless for a password: four of about twelve characters is a
        meaningful fraction of the search space, shown on screen and in any
        screenshot of it."""
        secret_value = "hunter2-with-a-tail-9876"  # danos:allow-secret
        store.put("mt5_password", secret_value)
        fp = store.fingerprint("mt5_password")
        assert fp is not None
        assert fp not in secret_value
        for i in range(len(secret_value) - 3):
            assert secret_value[i : i + 4] not in fp

    def test_a_short_secret_leaks_nothing_either(self, store: SecretStore) -> None:
        short = "abc12"  # danos:allow-secret
        store.put("mt5_password", short)
        fp = store.fingerprint("mt5_password")
        assert fp is not None
        assert short not in fp

    def test_the_fingerprint_is_stable_and_discriminating(self, store: SecretStore) -> None:
        """It still has to answer 'is this the key I just set?' and 'did it
        change?' - the two questions it exists for."""
        store.put("fred_api_key", "value-one-here")
        first = store.fingerprint("fred_api_key")
        store.put("fred_api_key", "value-one-here")
        assert store.fingerprint("fred_api_key") == first, "stable for the same value"
        store.put("fred_api_key", "value-two-here")
        assert store.fingerprint("fred_api_key") != first, "changes when the value does"

    def test_overwrite_is_atomic_and_leaves_no_tmp(
        self, store: SecretStore, tmp_path: Path
    ) -> None:
        store.put("fred_api_key", "first-value-here")
        store.put("fred_api_key", "second-value-here")
        assert store.get("fred_api_key") == "second-value-here"
        assert not list((tmp_path / "vault").glob("*.tmp"))


class TestRedaction:
    def setup_method(self) -> None:
        redaction.SECRETS.clear()

    def teardown_method(self) -> None:
        redaction.SECRETS.clear()

    def test_scrubs_tracked_value_from_text(self) -> None:
        redaction.SECRETS.track("sk-ant-supersecret")
        assert "sk-ant-supersecret" not in redaction.SECRETS.scrub(
            "calling api with sk-ant-supersecret now"
        )

    def test_scrubs_from_log_records(self, caplog: pytest.LogCaptureFixture) -> None:
        # Wholly fictional. Never put a real identifier in a fixture, not even the
        # non-secret half - fixtures outlive the reason you thought it was fine.
        token = "0000000000:TEST-FIXTURE-NOT-A-REAL-TOKEN"
        redaction.SECRETS.track(token)
        logger = logging.getLogger("danos.test.redaction")
        logger.addFilter(redaction.SecretRedactingFilter())
        with caplog.at_level(logging.INFO, logger="danos.test.redaction"):
            logger.info("telegram auth failed for %s", token)
        assert token not in caplog.text
        assert redaction.REDACTED in caplog.text

    def test_scrubs_nested_payloads(self) -> None:
        redaction.SECRETS.track("sk-ant-nested-secret")
        payload = {
            "outer": {"inner": ["prefix sk-ant-nested-secret suffix"]},
            "count": 3,
        }
        out = redaction.redact_mapping(payload)
        assert "sk-ant-nested-secret" not in str(out)
        assert out["count"] == 3

    def test_short_values_are_not_tracked(self) -> None:
        # Tracking "abc" would redact the substring out of unrelated text.
        redaction.SECRETS.track("abc")
        assert len(redaction.SECRETS) == 0

    def test_untrack_stops_scrubbing(self) -> None:
        redaction.SECRETS.track("sk-ant-temporary")
        redaction.SECRETS.untrack("sk-ant-temporary")
        assert redaction.SECRETS.scrub("sk-ant-temporary") == "sk-ant-temporary"


class TestRegistry:
    def test_every_key_declares_who_needs_it(self) -> None:
        for s in REGISTRY:
            assert s.required_by, f"{s.name} has no required_by; readiness cannot report it"

    def test_optional_keys_explain_what_goes_dormant(self) -> None:
        for s in REGISTRY:
            if s.optional:
                assert s.dormant_capability, (
                    f"{s.name} is optional but does not say what is lost without it"
                )

    def test_broker_and_llm_credentials_are_marked_secret(self) -> None:
        must_be_secret = {"mt5_password", "llm_api_key", "telegram_bot_token"}
        assert must_be_secret <= secret_names()

    def test_llm_selection_fields_are_not_secret(self) -> None:
        """Provider name, model id and base URL are configuration, not credentials.

        Marking them secret would redact them out of exactly the logs you need
        when a debate fails and you are trying to work out which model ran.
        """
        assert not {"llm_provider", "llm_model", "llm_base_url"} & secret_names()

    def test_the_council_is_entirely_optional(self) -> None:
        """M1 and M2 need no tokens. Data, forecast, MT5 bridge and replay all
        run with zero LLM configuration, and the system degrades to Kronos-only
        rather than refusing to start."""
        from danos_config.registry import BY_NAME

        llm_keys = [k for k in BY_NAME.values() if k.group.value == "llm"]
        assert llm_keys
        assert all(k.optional for k in llm_keys), (
            "an unset LLM key must be a dormant capability, not a blocker"
        )

    def test_no_llm_key_blocks_no_service(self) -> None:
        missing = {"llm_provider", "llm_api_key", "llm_model", "llm_base_url"}
        assert blocking_services(missing) == {}

    def test_identifiers_are_not_marked_secret(self) -> None:
        # An account number and a server name are identifiers, not credentials.
        # Marking them secret would redact them out of the logs you need.
        assert "mt5_login" not in secret_names()
        assert "mt5_server" not in secret_names()

    def test_blocking_services_ignores_optional_keys(self) -> None:
        blocked = blocking_services({"polygon_api_key"})
        assert blocked == {}

    def test_blocking_services_reports_required_keys(self) -> None:
        blocked = blocking_services({"mt5_password"})
        assert "desk" in blocked
        assert "mt5-bridge" in blocked
        assert blocked["desk"] == ["mt5_password"]

    def test_env_var_naming(self) -> None:
        assert env_var_name("mt5_login") == "DANOS_MT5_LOGIN"


class TestNoRevealByConstruction:
    def test_no_endpoint_returns_a_secret_value(self) -> None:
        """The absence of a reveal endpoint is a security control, so it is tested.

        Any future route whose response model exposes a raw secret value should
        fail here. Secrets can be replaced, never read back.
        """
        from danos_config.app import KeyStatus

        forbidden = {"value", "secret", "plaintext", "token", "password", "key_value"}
        assert not (forbidden & set(KeyStatus.model_fields)), (
            "KeyStatus must never carry a secret value field"
        )

    def test_only_sanctioned_functions_read_secret_values(self) -> None:
        """`store.get()` is the only way to obtain a plaintext secret.

        Every caller is named below. Any unlisted one is
        a new path by which a secret can escape, so it fails here until it is
        deliberately added to this allowlist.
        """
        import ast

        source = Path(__file__).parents[1] / "src" / "danos_config" / "app.py"
        tree = ast.parse(source.read_text())

        def body_excluding_nested(fn: ast.AST) -> list[ast.AST]:
            """Nodes belonging to THIS function, not to functions defined inside it."""
            out: list[ast.AST] = []
            stack = list(ast.iter_child_nodes(fn))
            while stack:
                node = stack.pop()
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue  # attributed to the nested function, not this one
                out.append(node)
                stack.extend(ast.iter_child_nodes(node))
            return out

        def reads_a_secret(node: ast.AST) -> bool:
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "store"
            )

        callers: set[str] = {
            fn.name
            for fn in ast.walk(tree)
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
            and any(reads_a_secret(n) for n in body_excluding_nested(fn))
        }

        sanctioned = {
            "_reload_redaction",  # rebuilds the redaction set
            "generate_env",  # writes the 0600 runtime env services read at boot
            "set_key",  # untracks the previous value before replacing it
            # Writes a NARROW 0600 env file for one third-party container,
            # under that upstream's own variable names. Added deliberately:
            # an engine in its own container reads neither our vault nor our
            # naming, and the alternative - env_file on the whole runtime env -
            # hands the most internet-exposed process in the compose file every
            # secret DanOS holds.
            "generate_container_env",
            "clear_key",  # untracks the value before deleting it
            "_revalidate_cohort",  # re-checks interdependent keys (MT5 triple)
        }
        assert callers <= sanctioned, (
            f"unsanctioned readers of plaintext secrets: {sorted(callers - sanctioned)}"
        )

    def test_no_route_path_suggests_retrieval(self) -> None:
        from danos_config.app import create_app

        app = create_app(Path("/tmp/danos-test-routes"))  # noqa: S108
        for route in app.routes:
            path = getattr(route, "path", "")
            methods: set[str] = getattr(route, "methods", set()) or set()
            if "GET" in methods:
                assert not any(
                    w in path.lower() for w in ("value", "secret", "reveal", "plaintext")
                ), f"GET {path} looks like a retrieval route"


class TestUntestedIsNotValid:
    """A credential reporting "valid" when nothing verified it is false assurance.

    This shipped: mt5_password rendered as VALID because ValidationResult.untested()
    had ok=True and the UI mapped ok -> "valid". On a broker password that is the
    difference between "we proved this works" and "we stored whatever you typed".
    """

    def test_untested_is_flagged_as_untested(self) -> None:
        from danos_config.validators import ValidationResult

        r = ValidationResult.untested("bridge verifies this at startup")
        assert r.ok is True, "untested is not a failure"
        assert r.tested is False, "but it must not claim to have been tested"

    def test_passed_and_failed_are_both_tested(self) -> None:
        from danos_config.validators import ValidationResult

        assert ValidationResult.passed().tested is True
        assert ValidationResult.failed("nope").tested is True

    def test_the_three_states_are_distinguishable(self) -> None:
        from danos_config.validators import ValidationResult

        def render(r: ValidationResult) -> str:
            if not r.tested:
                return "untested"
            return "valid" if r.ok else "invalid"

        assert render(ValidationResult.passed()) == "valid"
        assert render(ValidationResult.failed("x")) == "invalid"
        assert render(ValidationResult.untested()) == "untested"


class TestTheVaultPage:
    """The page is write-only BY CONSTRUCTION, not by policy.

    /keys has no value field, so the page cannot render a secret even if its
    JavaScript tried to. That is a stronger guarantee than a permission check,
    which can be misconfigured.
    """

    def test_the_page_is_served(self) -> None:
        from danos_config.page import render_vault_page

        html = render_vault_page()
        assert "DanOS" in html
        assert "Vault" in html

    def test_it_never_asks_for_a_value(self) -> None:
        """There is no reveal endpoint. A page that fetched one would 404
        forever; a page that expected `k.value` would render undefined."""
        from danos_config.page import render_vault_page

        html = render_vault_page()
        assert "/reveal" not in html
        assert "k.value" not in html
        assert ".value)" not in html.replace("input.value", "")

    def test_inputs_are_password_type_with_autocomplete_off(self) -> None:
        """A plain text field is shoulder-readable and lands in form history;
        an autocompleting one invites a password manager to fill an unrelated
        credential into a field that writes to a trading vault."""
        from danos_config.page import render_vault_page

        html = render_vault_page()
        assert 'type="password"' in html
        assert 'autocomplete="off"' in html

    def test_the_field_is_cleared_after_submitting(self) -> None:
        """A secret sitting in a DOM node is a secret in a screenshot."""
        from danos_config.page import render_vault_page

        assert render_vault_page().count('input.value = ""') >= 2

    def test_saved_is_not_reported_as_valid(self) -> None:
        """A key that was stored but could not be proven must not render as
        working - that is the untested-as-valid bug this project already had
        once, on a broker password."""
        from danos_config.page import render_vault_page

        html = render_vault_page()
        assert 'body.status === "valid"' in html
        assert "NOT verified" in html

    def test_it_is_self_contained(self) -> None:
        from danos_config.page import render_vault_page

        html = render_vault_page()
        for offender in ("http://", "cdn.", "unpkg", "googleapis"):
            assert offender not in html, offender

    def test_the_route_is_registered_and_is_a_GET(self) -> None:
        from danos_config.app import create_app

        app = create_app(Path("/tmp/danos-test-page-routes"))  # noqa: S108
        root = [r for r in app.routes if getattr(r, "path", None) == "/"]
        assert root, "the vault page is not served at /"
        assert set(root[0].methods) <= {"GET", "HEAD"}  # type: ignore[attr-defined]


class TestAReadOnlyMountIsUsable:
    """The runner mounts the vault `:ro` because it only READS secrets - which
    is the correct way to mount it. That crash-looped the runner.

    `_enforce_store_permissions` caught only PermissionError. A read-only
    filesystem raises EROFS, which is an OSError and NOT a PermissionError, so
    it went straight past the handler whose own docstring promised to "VERIFY
    it rather than assume it". Every read-only consumer died at construction.
    """

    def test_a_store_that_cannot_be_chmodded_still_opens(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store_dir = tmp_path / "vault"
        store_dir.mkdir(mode=0o700)

        def read_only(*_a: object, **_k: object) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr(os, "chmod", read_only)
        # Must not raise. The mode is already 0700, so there is nothing to fix.
        SecretStore(store_dir, b"k" * 32)

    def test_a_read_only_store_that_is_TOO_OPEN_is_still_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Falling back to verification must not become falling back to
        shrugging. A world-readable store leaks which keys exist and when they
        changed, and on a read-only mount it cannot be fixed from in here."""
        store_dir = tmp_path / "vault"
        store_dir.mkdir(mode=0o755)

        def read_only(*_a: object, **_k: object) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        monkeypatch.setattr(os, "chmod", read_only)
        with pytest.raises(VaultLockedError, match="Refusing to start"):
            SecretStore(store_dir, b"k" * 32)

    def test_permission_denied_is_handled_the_same_way(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The original case this handler was written for still works."""
        store_dir = tmp_path / "vault"
        store_dir.mkdir(mode=0o700)

        def not_owner(*_a: object, **_k: object) -> None:
            raise PermissionError(errno.EPERM, "Operation not permitted")

        monkeypatch.setattr(os, "chmod", not_owner)
        SecretStore(store_dir, b"k" * 32)


class TestAContainerGetsOnlyItsOwnKeys:
    """An upstream engine in its own container reads neither our vault nor our
    naming. The alternative to a narrow file - `env_file` on the whole runtime
    env - hands the most internet-exposed process in the compose file every
    secret DanOS holds.
    """

    def test_only_keys_naming_that_service_are_selected(self) -> None:
        from danos_config.registry import REGISTRY, keys_for_container

        openbb = keys_for_container("openbb")
        assert openbb, "the openbb news key should name openbb as its consumer"
        assert all(s.consumed_by == "openbb" for s in openbb)
        assert len(openbb) < len(REGISTRY)

    def test_broker_and_llm_secrets_are_NOT_given_to_openbb(self) -> None:
        """The specific thing that must never happen."""
        from danos_config.registry import keys_for_container

        names = {s.name for s in keys_for_container("openbb")}
        for forbidden in ("mt5_password", "mt5_bridge_token", "llm_api_key",
                          "telegram_bot_token"):
            assert forbidden not in names

    def test_an_unknown_service_gets_NOTHING(self) -> None:
        """Empty is the safe direction: a container that should have had a key
        gets none and says so, rather than every container receiving every
        secret because a list was easy to widen."""
        from danos_config.registry import keys_for_container

        assert keys_for_container("not-a-service") == []

    def test_the_key_is_written_under_the_UPSTREAMS_name(self) -> None:
        """OpenBB wants FMP_API_KEY. DANOS_OPENBB_NEWS_API_KEY means nothing to
        it, and a file full of names it ignores looks identical to a missing
        key - which in turn looks identical to a quiet news day."""
        from danos_config.registry import keys_for_container

        spec = keys_for_container("openbb")[0]
        assert spec.env_alias == "FMP_API_KEY"
