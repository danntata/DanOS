"""BrokerAdapter: one Protocol, several venues.

    ┌────────────────┐
    │ BrokerAdapter  │
    │  account()     │
    │  positions()   │
    │  place()       │
    │  flatten_all() │
    └───────┬────────┘
            │
   ┌────────┼─────────┬──────────────┐
   ▼        ▼         ▼              ▼
 MT5Bridge  IBKR   Replay        Fake
 (Wine+RPyC) (M2   (recorded     (tests)
              pivot) tape)

WHY A PROTOCOL AND NOT A CLASS: the MT5 bridge is the only integration in this
system with no published production track record, running a Windows GUI app
under Wine behind an RPyC socket. It has a 10-day proving window, and if it does
not hold, FX and metals route through IBKR instead.

That pivot has to be an IMPLEMENTATION, not a rewrite. Everything upstream -
the mandate, the mode machine, reconciliation, the desk loop - speaks this
Protocol and never names a venue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from danos_contracts import ExecutionMode, Side
from danos_contracts.events import Fill, OrderValidated


class BrokerError(RuntimeError):
    """Base for anything the venue refused or could not do."""


class BrokerUnavailableError(BrokerError):
    """Cannot reach the venue. Distinct from a rejection: unreachable is a
    staleness/demotion condition, a rejection is a decision."""


class AccountMismatchError(BrokerError):
    """The connected account is not the one this adapter is bound to.

    THE most dangerous failure available here, and the reason the guard exists:
    an order filling on the wrong account is silent, lands in someone else's
    position book, and is typically discovered from a broker statement.
    """


@dataclass(frozen=True, slots=True)
class AccountInfo:
    """Normalizes at the boundary so nothing downstream has to be defensive.

    MetaTrader returns the account login as an INT; the vault stores it as a
    string; `Fill.account_login` is a Pydantic `str` and rejects an int outright.
    A dataclass annotation is not enforced at runtime, so without this an int
    would flow straight through the guard (which compares with str() and is
    fine) and blow up two layers later when a Fill is constructed.

    Coerce once, here, rather than making every consumer remember.
    """

    login: str
    server: str
    currency: str
    balance: Decimal
    equity: Decimal
    margin_used: Decimal
    margin_free: Decimal

    def __post_init__(self) -> None:
        # mypy calls this branch unreachable because the annotation says `str`.
        # The annotation is exactly what cannot be trusted: this object is built
        # from an RPyC payload, where MetaTrader supplies an int and nothing
        # checks it. The guard defends against the type system being wrong.
        if not isinstance(self.login, str):
            object.__setattr__(self, "login", str(self.login))  # type: ignore[unreachable]


@dataclass(frozen=True, slots=True)
class Position:
    ticket: str
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    opened_at: datetime
    unrealised: Decimal


@runtime_checkable
class BrokerAdapter(Protocol):
    name: str
    expected_login: str

    async def connect(self) -> None: ...  # pragma: no cover - protocol

    async def close(self) -> None: ...  # pragma: no cover - protocol

    async def healthy(self) -> bool: ...  # pragma: no cover - protocol

    async def account(self) -> AccountInfo: ...  # pragma: no cover - protocol

    async def positions(self) -> list[Position]: ...  # pragma: no cover - protocol

    async def place(self, order: OrderValidated) -> Fill: ...  # pragma: no cover - protocol

    async def flatten_all(self) -> list[Fill]: ...  # pragma: no cover - protocol


class AccountBoundBroker:
    """Wraps any adapter and refuses to send on the wrong account.

        place(order)
            │
            ├─ 1. account_info().login == expected_login ?
            │       NO  ──► AccountMismatchError. NOTHING is sent.
            │       YES ──► continue
            │
            └─ 2. delegate.place(order)

    WHY THIS EXISTS AS A WRAPPER RATHER THAN A CONVENTION:

    MetaTrader's Python API does IPC against ONE running terminal, and
    `mt5.login()` mutates that terminal's active account GLOBALLY. A reconnect,
    a retry, or a second process touching the same terminal can silently
    re-point it. The rule "one bridge, one account" is necessary but not
    sufficient, because it only holds while nothing goes wrong.

    Checking on every send costs one cheap call and converts a silent
    wrong-account fill into a loud refusal. That trade is not close.

    The check is re-run per order rather than cached, deliberately: a cached
    identity is exactly what a mid-session re-login invalidates.
    """

    def __init__(self, delegate: BrokerAdapter, *, expected_login: str) -> None:
        if not expected_login:
            msg = "expected_login is required; an unbound broker must not exist"
            raise ValueError(msg)
        self._delegate = delegate
        self.expected_login = expected_login
        self.name = f"bound({delegate.name})"
        self.mismatches_detected = 0

    async def connect(self) -> None:
        await self._delegate.connect()
        # Fail at startup rather than at the first order.
        await self._assert_bound()

    async def close(self) -> None:
        await self._delegate.close()

    async def healthy(self) -> bool:
        if not await self._delegate.healthy():
            return False
        try:
            await self._assert_bound()
        except (AccountMismatchError, BrokerUnavailableError):
            return False
        return True

    async def account(self) -> AccountInfo:
        return await self._delegate.account()

    async def positions(self) -> list[Position]:
        return await self._delegate.positions()

    async def _assert_bound(self) -> AccountInfo:
        info = await self._delegate.account()
        if str(info.login) != str(self.expected_login):
            self.mismatches_detected += 1
            msg = (
                f"REFUSING TO SEND: terminal is logged into account {info.login} "
                f"but this bridge is bound to {self.expected_login}. "
                f"An order here would fill on the wrong account. "
                f"One bridge per account, always - never share a terminal."
            )
            raise AccountMismatchError(msg)
        return info

    async def place(self, order: OrderValidated) -> Fill:
        await self._assert_bound()
        return await self._delegate.place(order)

    async def flatten_all(self) -> list[Fill]:
        # Flatten is checked too. Closing someone else's positions is as bad as
        # opening one on their account.
        await self._assert_bound()
        return await self._delegate.flatten_all()


def slippage_bps(*, expected: Decimal, filled: Decimal, side: Side) -> float:
    """Signed slippage. NEGATIVE is in your favour.

    Sign convention stated explicitly because getting it backwards inverts the
    slippage-based demotion trigger, which would then fire on good fills and
    stay silent on bad ones.
    """
    if expected == 0:
        return 0.0
    raw = (filled - expected) / expected * Decimal(10_000)
    return float(raw if side is Side.BUY else -raw)


def mode_permits_send(mode: ExecutionMode) -> bool:
    """shadow and paper never touch the network. Belt to the mandate's braces."""
    return mode.sends_broker_packets
