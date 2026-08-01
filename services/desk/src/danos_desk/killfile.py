"""The kill switch that works when nothing else does.

    touch data/runtime/KILL

That is the whole interface. No database, no HTTP, no session cookie, no
healthy runner, no Redis. A file on a disk the operator can already reach.

WHY THIS EXISTS ALONGSIDE THE ADMIN BUTTON. The admin kill is better in every
way that matters on a normal day: it names a human, it flattens the book, it
writes an audit row. It also requires Postgres to accept an INSERT, the runner
to be draining its control queue, and the config container to be serving. Each
of those is a thing that can be broken at the moment you most want to stop
trading - and "the kill switch needs three services up" is the sentence you do
not want to discover during an incident.

So this one is deliberately stupid. Checking it costs one stat() call, it is
checked on the SAME line of the safety ordering as the in-memory kill flag,
and it cannot be cleared from inside the system: no endpoint deletes it, and
`rearm` does not touch it. Removing the file is a deliberate act on the host,
which is exactly the property a kill switch should have.

WHAT IT DOES NOT DO. It does not flatten the book. Flattening needs a broker
connection, and this must keep working when there isn't one. It stops the desk
opening anything new; closing what is already open is the admin kill's job, or
yours in the terminal. A kill switch that can only work when the network does
is not the one you want in reserve.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("danos.desk.killfile")

DEFAULT_KILL_FILE = Path("/data/runtime/KILL")

# A file that is present but unreadable still counts. The operator's intent is
# expressed by the file EXISTING; a permissions problem must not be the thing
# that decides whether the desk keeps trading.
MAX_REASON_BYTES = 4096


@dataclass(frozen=True, slots=True)
class KillFile:
    """Presence means stop. Absence means nothing at all.

    Absence is not "safe to trade" - it is only "this particular switch is not
    engaged". Every other check in the safety ordering still runs.
    """

    path: Path = DEFAULT_KILL_FILE

    @classmethod
    def from_env(cls, get: object = None) -> KillFile:
        getter = os.environ.get if get is None else get
        raw = (getter("DANOS_KILL_FILE") or "").strip()  # type: ignore[operator]
        return cls(path=Path(raw) if raw else DEFAULT_KILL_FILE)

    def engaged(self) -> bool:
        """One stat(). Cheap enough to call before every order.

        Any OSError counts as ENGAGED, not as absent. A disk that cannot answer
        "does this file exist" is not a disk to keep trading on, and the
        alternative - treating an unreadable filesystem as permission to
        continue - fails open at the worst possible moment.
        """
        try:
            return self.path.exists()
        except OSError:
            log.exception("cannot stat %s - treating the kill switch as ENGAGED", self.path)
            return True

    def reason(self) -> str:
        """Whatever the operator wrote into the file, if anything.

        `echo "spread blew out" > data/runtime/KILL` puts the reason in the
        log next to the halt. An empty file is perfectly valid and common -
        the presence is the message.
        """
        try:
            text = self.path.read_bytes()[:MAX_REASON_BYTES].decode("utf-8", "replace")
        except OSError:
            return "kill file present (unreadable)"
        stripped = text.strip()
        return stripped or "kill file present (no reason given)"
