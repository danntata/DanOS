"""DanOS broker adapters.

One Protocol; MT5, IBKR and replay behind it. Nothing upstream names a venue,
so the MT5-to-IBKR pivot is an implementation rather than a rewrite.
"""

from __future__ import annotations

from danos_broker.adapter import (
    AccountBoundBroker,
    AccountInfo,
    AccountMismatchError,
    BrokerAdapter,
    BrokerError,
    BrokerUnavailableError,
    Position,
    mode_permits_send,
    slippage_bps,
)
from danos_broker.replay import ReplayBroker, ReplayCosts, ReplayStats
from danos_broker.rest import Mt5RestBridge

__version__ = "0.1.0"

__all__ = [
    "Mt5RestBridge",
    "AccountBoundBroker",
    "AccountInfo",
    "AccountMismatchError",
    "BrokerAdapter",
    "BrokerError",
    "BrokerUnavailableError",
    "Position",
    "ReplayBroker",
    "ReplayCosts",
    "ReplayStats",
    "mode_permits_send",
    "slippage_bps",
]
