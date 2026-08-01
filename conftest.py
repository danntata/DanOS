"""Auth for the test process, for the WHOLE repository.

AT THE ROOT, NOT ONE PER SERVICE. Two services needed this and both had an
identical copy - and pytest imports every rootless `conftest.py` under the bare
module name `conftest`, so mypy saw duplicate modules, reported that one
error, and checked ZERO of the 102 source files in the tree.

The surfaces REFUSE TO START without a password, which is the point - so tests
configure one exactly as production does rather than being handed a bypass. A
test-only exemption would mean the fail-closed path is the one that never runs
under test.

SET AT IMPORT, NOT IN A FIXTURE. Both apps do `app = create_app()` at module
scope so uvicorn can find them, which means the auth config is read when the
module is IMPORTED - before any fixture could run. conftest is imported first,
so this is the only place early enough.

`setdefault`, so a service that wants its own credential still wins.

The fail-closed behaviour itself is asserted in packages/webauth/tests.
"""

from __future__ import annotations

import os

from danos_webauth import hash_password

TEST_PASSWORD = "test-operator-password"  # noqa: S105  # danos:allow-secret

os.environ.setdefault("DANOS_UI_PASSWORD_HASH", hash_password(TEST_PASSWORD))
os.environ.setdefault("DANOS_UI_SESSION_SECRET", "t" * 48)
