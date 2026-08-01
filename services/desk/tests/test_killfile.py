"""The kill switch that works when nothing else does.

    touch data/runtime/KILL

The admin kill is better on a normal day: it names a human, flattens the book,
writes an audit row. It also needs Postgres to accept an INSERT, the runner to
be draining its queue, and the config container to be serving. "The kill switch
needs three services up" is not a sentence you want to discover during an
incident, so this one needs a disk and nothing else.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from danos_desk.killfile import DEFAULT_KILL_FILE, KillFile


class TestPresenceIsTheMessage:
    def test_an_absent_file_is_not_engaged(self, tmp_path: Path) -> None:
        assert KillFile(tmp_path / "KILL").engaged() is False

    def test_an_empty_file_engages(self, tmp_path: Path) -> None:
        """`touch` is the documented interface. Requiring content would mean a
        kill that fails because someone did not write a sentence."""
        path = tmp_path / "KILL"
        path.touch()
        assert KillFile(path).engaged() is True

    def test_the_reason_comes_from_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "KILL"
        path.write_text("spread blew out on XAUUSD\n")
        assert "spread blew out" in KillFile(path).reason()

    def test_an_empty_file_still_reports_something_useful(self, tmp_path: Path) -> None:
        path = tmp_path / "KILL"
        path.touch()
        assert "no reason given" in KillFile(path).reason()

    def test_a_giant_file_does_not_load_a_giant_string(self, tmp_path: Path) -> None:
        """The reason goes into a log line. An operator who redirects a log
        into the kill file should not take the process down with it."""
        path = tmp_path / "KILL"
        path.write_bytes(b"x" * 10_000_000)
        assert len(KillFile(path).reason()) <= 4096


class TestItFailsClosed:
    def test_an_unstattable_path_counts_as_ENGAGED(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A disk that cannot answer "does this file exist" is not a disk to
        keep trading on. The alternative - treating an unreadable filesystem
        as permission to continue - fails open at the worst moment."""
        path = tmp_path / "KILL"

        def boom(self: Path) -> bool:
            raise OSError(5, "I/O error")

        monkeypatch.setattr(Path, "exists", boom)
        assert KillFile(path).engaged() is True

    def test_an_unreadable_file_is_still_engaged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The intent is expressed by the file EXISTING. A permissions problem
        must not be the thing that decides whether the desk keeps trading."""
        path = tmp_path / "KILL"
        path.touch()

        def boom(self: Path) -> bytes:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(Path, "read_bytes", boom)
        kf = KillFile(path)
        assert kf.engaged() is True
        assert "unreadable" in kf.reason()


class TestConfiguration:
    def test_it_defaults_to_the_runtime_directory(self) -> None:
        assert KillFile.from_env({}.get).path == DEFAULT_KILL_FILE

    def test_the_path_is_overridable(self) -> None:
        env = {"DANOS_KILL_FILE": "/srv/danos/other-KILL"}
        assert KillFile.from_env(env.get).path == Path("/srv/danos/other-KILL")

    def test_a_blank_override_falls_back_rather_than_pointing_at_nothing(self) -> None:
        """An empty env var is how a compose file with an unset variable
        arrives. Path("") is the current directory, which exists - so the kill
        switch would read as permanently ENGAGED and the desk would never
        trade again."""
        assert KillFile.from_env({"DANOS_KILL_FILE": "  "}.get).path == DEFAULT_KILL_FILE
