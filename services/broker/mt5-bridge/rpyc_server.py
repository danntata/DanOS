"""RPyC server exposing the MetaTrader5 module. Runs INSIDE Wine.

    DanOS Mt5Bridge ──RPyC──► this ──► MetaTrader5 ──IPC──► terminal.exe

Deliberately dumb. It exposes the MT5 module and nothing else: no order
construction, no retcode interpretation, no retries, no state. All of that lives
in danos_broker.mt5 on the Linux side where it is testable without Wine.

The rule this enforces: THIS FILE MUST NEVER MAKE A TRADING DECISION. It is a
transport. Anything resembling judgement here would be judgement that no test
on the Linux side can reach.

SECURITY: binds to 0.0.0.0 inside the container, but the port is never published
to the host - only reachable on the compose network. RPyC with allow_all_attrs
is effectively remote code execution, so exposing 18812 beyond the compose
network would hand anyone on it a shell in your trading terminal.
"""

from __future__ import annotations

import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [mt5-rpyc] %(message)s",
)
log = logging.getLogger("mt5-rpyc")

try:
    import rpyc
    from rpyc.utils.server import ThreadedServer
except ImportError:
    log.exception("rpyc missing inside the Wine prefix")
    sys.exit(1)

try:
    import MetaTrader5 as mt5  # noqa: N813
except ImportError:
    log.exception(
        "MetaTrader5 not importable. This package is WINDOWS ONLY and must be "
        "installed into the Wine prefix's Python, not the host's."
    )
    sys.exit(1)


class Mt5Service(rpyc.Service):
    """Exposes the MT5 module verbatim."""

    def on_connect(self, conn: object) -> None:
        log.info("client connected")

    def on_disconnect(self, conn: object) -> None:
        log.info("client disconnected")

    # `exposed_mt5` is how RPyC surfaces the attribute to the client.
    exposed_mt5 = mt5

    def exposed_ping(self) -> str:
        return "pong"

    def exposed_terminal_ready(self) -> bool:
        """Is the terminal up, logged in, AND allowed to trade?

        All three, because a terminal can be connected and logged in while
        AutoTrading is off - which rejects every order with retcode 10027 while
        looking perfectly healthy.
        """
        info = mt5.terminal_info()
        if info is None:
            return False
        return bool(getattr(info, "connected", False) and getattr(info, "trade_allowed", False))


def main() -> None:
    if not mt5.initialize():
        log.error("mt5.initialize() failed: %s", mt5.last_error())
        # Do NOT exit: the terminal may still be starting, or awaiting a
        # first manual login via noVNC. Serve anyway so the client gets a
        # clear "not ready" rather than a connection refused.
        log.warning("serving anyway; clients will see terminal_ready() == False")

    log.info("RPyC server listening on 18812")
    ThreadedServer(
        Mt5Service,
        port=18812,
        protocol_config={
            # Required for the client to reach into the mt5 module. This is
            # effectively RCE, which is exactly why 18812 is never published
            # outside the compose network.
            "allow_all_attrs": True,
            "allow_public_attrs": True,
            "sync_request_timeout": 60,
        },
    ).start()


if __name__ == "__main__":
    main()
