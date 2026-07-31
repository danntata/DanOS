"""Architectural invariants, enforced rather than documented.

These are the rules that are easy to state, easy to agree with, and easy to break
at 1am while making something work. A comment does not stop that. A failing test
does.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _imports(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError:  # pragma: no cover
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _python_files(*dirs: str) -> list[Path]:
    out: list[Path] = []
    for d in dirs:
        base = ROOT / d
        if base.exists():
            out.extend(p for p in base.rglob("*.py") if ".venv" not in p.parts)
    return out


class TestStrategiesAreNotCore:
    """A strategy is an INPUT to DanOS, not a part of it.

    If core code imports a specific strategy, the system has quietly become that
    strategy's implementation and can no longer be neutral about whether it works.
    """

    def test_core_never_imports_a_strategy(self) -> None:
        offenders: list[str] = []
        for path in _python_files("packages", "services"):
            bad = {i for i in _imports(path) if i.startswith(("danos_slk", "strategies"))}
            if bad:
                offenders.append(f"{path.relative_to(ROOT)} imports {sorted(bad)}")
        assert not offenders, "core must not depend on a strategy:\n" + "\n".join(offenders)

    def test_root_project_does_not_require_a_strategy(self) -> None:
        """A strategy may be a dev/test dependency, never a runtime one.

        Parses [project].dependencies specifically. A text search would false-positive
        on [tool.uv.sources], where mapping danos-slk to a workspace path is correct.
        """
        import tomllib

        with (ROOT / "pyproject.toml").open("rb") as fh:
            cfg = tomllib.load(fh)

        runtime = cfg.get("project", {}).get("dependencies", [])
        strategy_deps = [d for d in runtime if "slk" in d or "strateg" in d]
        assert not strategy_deps, (
            f"{strategy_deps} in [project].dependencies; strategies belong in the dev group"
        )

        dev = cfg.get("dependency-groups", {}).get("dev", [])
        assert any("slk" in d for d in dev), "danos-slk should still be installed for tests"

    def test_strategies_only_depend_on_contracts(self) -> None:
        allowed_prefixes = ("danos_contracts", "danos_slk")
        offenders: list[str] = []
        for path in _python_files("strategies"):
            for imp in _imports(path):
                if imp.startswith("danos_") and not imp.startswith(allowed_prefixes):
                    offenders.append(f"{path.relative_to(ROOT)} imports {imp}")
        assert not offenders, "strategies may only import danos_contracts:\n" + "\n".join(offenders)


class TestNoCryptoAnywhere:
    """REV3 premise 6: no crypto as instrument, adapter, connector, or test venue."""

    def test_asset_class_enum_has_no_crypto(self) -> None:
        from danos_contracts import AssetClass

        values = {m.value for m in AssetClass}
        assert not values & {"crypto", "coin", "digital_asset"}

    @pytest.mark.parametrize("banned", ["ccxt", "binance", "bybit", "okx", "hyperliquid"])
    def test_no_crypto_venue_imports(self, banned: str) -> None:
        offenders = [
            str(p.relative_to(ROOT))
            for p in _python_files("packages", "services", "strategies")
            if any(banned in i.lower() for i in _imports(p))
        ]
        assert not offenders, f"{banned} imported in: {offenders}"


class TestAgplBoundary:
    """OpenBB and Fincept are AGPL. DanOS talks to them out-of-process ONLY.

    Process separation is the well-understood safe side of the derivative-work
    line, it costs nothing because it is already the architecture, and it keeps
    the option of publishing this repo open rather than foreclosed.
    """

    @pytest.mark.parametrize("banned", ["openbb", "fincept"])
    def test_no_in_process_import_of_agpl_components(self, banned: str) -> None:
        offenders = [
            str(p.relative_to(ROOT))
            for p in _python_files("packages", "services", "strategies")
            if any(i.lower().startswith(banned) for i in _imports(p))
        ]
        assert not offenders, (
            f"{banned} imported in-process by: {offenders}. "
            f"Talk to it over HTTP/MCP in its own container instead."
        )
