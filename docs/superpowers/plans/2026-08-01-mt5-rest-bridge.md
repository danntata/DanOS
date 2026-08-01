# MT5 REST Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the RPyC MT5 transport with a seven-endpoint REST boundary that runs identically under Wine on a Mac, under Wine on an x86_64 VPS, and natively on Windows.

**Architecture:** A FastAPI server runs *inside* the Wine prefix next to `terminal64.exe` and exposes exactly the seven operations `BrokerAdapter` defines. `Mt5RestBridge` implements `BrokerAdapter` on the DanOS side and is a drop-in peer of `ReplayBroker`. `/place` is idempotent behind a client-supplied key. Bridge silence feeds the existing `BRIDGE_STALENESS` demotion trigger, which nothing currently populates.

**Tech Stack:** Python 3.12, FastAPI, httpx, Pydantic v2, pytest. Windows Python 3.11 embeddable inside the Wine prefix (`numpy<2`).

## Global Constraints

- Python `>=3.12,<3.13` for DanOS packages; the in-Wine bridge server runs Windows Python 3.11.
- `numpy<2` inside Wine — 2.x calls `ucrtbase.dll.crealf`, unimplemented in Wine 8, and aborts at import.
- `ruff check .`, `ruff format --check .`, `mypy packages services strategies tests` must all pass before every commit.
- `filterwarnings = ["error"]` is set — a `DeprecationWarning` is a test failure.
- The bearer token is required on every deployment, including the compose-internal prod path.
- Secrets never appear in a URL, a log line, or an error body.
- `scripts/scan-secrets.sh` must stay clean; test fixtures holding credential-shaped strings mark themselves `# danos:allow-secret`.
- Never change `BrokerAdapter`'s seven method signatures. Every adapter must remain substitutable.

---

## File Structure

| Path | Responsibility |
|---|---|
| `services/broker/src/danos_broker/wire.py` | **Create.** Pydantic request/response models shared by client and server. The single definition of what crosses the wire. |
| `services/broker/src/danos_broker/rest.py` | **Create.** `Mt5RestBridge` — `BrokerAdapter` over HTTP. Owns retries, the idempotency key, and staleness tracking. |
| `services/broker/mt5-bridge/bridge_server.py` | **Create.** FastAPI app that runs inside Wine and calls `MetaTrader5`. Replaces `rpyc_server.py`. |
| `services/broker/tests/test_wire.py` | **Create.** Round-trip and coercion tests for the wire models. |
| `services/broker/tests/test_rest_bridge.py` | **Create.** `Mt5RestBridge` against `httpx.MockTransport`. |
| `services/broker/tests/test_bridge_server.py` | **Create.** `bridge_server` against `FakeMt5`. |
| `services/broker/tests/test_adapter_contract.py` | **Create.** One assertion set run against every adapter so they cannot drift. |
| `services/broker/tests/fakes.py` | **Create.** `FakeMt5` moved out of `test_mt5.py` so two test modules can import it. |
| `services/runner/src/danos_runner/pipeline.py` | **Modify.** Feed `bridge_staleness_seconds` into `desk.handle`. |
| `services/runner/src/danos_runner/__main__.py` | **Modify.** `DANOS_BROKER` selects `replay` or `mt5`. |
| `services/broker/mt5-bridge/Dockerfile` | **Modify.** Serve HTTP instead of RPyC. |
| `docker-compose.yml` | **Modify.** Bridge port, token, healthcheck. |
| `scripts/mt5-smoke.sh` | **Create.** Manual smoke rig against the Mac. |

---

### Task 1: Wire models

**Files:**
- Create: `services/broker/src/danos_broker/wire.py`
- Test: `services/broker/tests/test_wire.py`

**Interfaces:**
- Consumes: `danos_contracts.events.Fill`, `OrderValidated`; `danos_contracts.Side`
- Produces: `AccountPayload`, `PositionPayload`, `PlaceRequest`, `PlaceResponse`, `FlattenResponse`, `HealthPayload`, `ErrorPayload`

- [ ] **Step 1: Write the failing test**

```python
# services/broker/tests/test_wire.py
"""The wire format. One definition, shared by client and server.

Two definitions of the same payload is how a client and server drift into
disagreeing about what a fill is, and the disagreement surfaces as a
mis-parsed price rather than an error.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from danos_broker.wire import AccountPayload, PositionPayload
from danos_contracts import Side


class TestAccountPayload:
    def test_login_is_coerced_to_str(self) -> None:
        """MetaTrader returns login as an INT. Fill.account_login is a
        Pydantic str and rejects an int outright, so the coercion has to
        happen at the boundary rather than two layers later."""
        payload = AccountPayload.model_validate(
            {
                "login": 52983217,
                "server": "ICMarketsSC-Demo",
                "currency": "USD",
                "balance": "10000.00",
                "equity": "10000.00",
                "margin_used": "0",
                "margin_free": "10000.00",
            }
        )
        assert payload.login == "52983217"
        assert isinstance(payload.login, str)

    def test_money_is_decimal_not_float(self) -> None:
        """A balance through binary floating point is a balance that
        disagrees with the broker statement."""
        payload = AccountPayload.model_validate(
            {
                "login": "1",
                "server": "s",
                "currency": "USD",
                "balance": "10000.10",
                "equity": "10000.10",
                "margin_used": "0",
                "margin_free": "10000.10",
            }
        )
        assert payload.balance == Decimal("10000.10")

    def test_an_unknown_field_is_refused(self) -> None:
        """extra='forbid': a server sending a field the client does not know
        about means the two have drifted, and silently ignoring it hides that."""
        with pytest.raises(ValueError, match="Extra inputs"):
            AccountPayload.model_validate(
                {
                    "login": "1",
                    "server": "s",
                    "currency": "USD",
                    "balance": "1",
                    "equity": "1",
                    "margin_used": "0",
                    "margin_free": "1",
                    "surprise": True,
                }
            )


class TestPositionPayload:
    def test_round_trips_through_json(self) -> None:
        original = PositionPayload(
            ticket="12345",
            symbol="XAUUSD",
            side=Side.BUY,
            volume=Decimal("0.10"),
            open_price=Decimal("3350.25"),
            stop_loss=Decimal("3340.00"),
            take_profit=None,
            opened_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
            unrealised=Decimal("-2.50"),
        )
        restored = PositionPayload.model_validate_json(original.model_dump_json())
        assert restored == original
        assert restored.take_profit is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest services/broker/tests/test_wire.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'danos_broker.wire'`

- [ ] **Step 3: Write the implementation**

```python
# services/broker/src/danos_broker/wire.py
"""What crosses the bridge boundary. ONE definition, shared by both sides.

The client imports these and so does the server. Two hand-written copies of
the same payload is how a client and a server drift into disagreeing about
what a fill is - and the disagreement surfaces as a mis-parsed price, not as
an error.

`extra="forbid"` throughout, deliberately. A field the other side does not
recognise means the two have drifted, and quietly ignoring it converts a
version mismatch into a wrong number.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from danos_contracts import ExecutionMode, Side
from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Wire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AccountPayload(_Wire):
    login: str
    server: str
    currency: str
    balance: Decimal
    equity: Decimal
    margin_used: Decimal
    margin_free: Decimal

    @field_validator("login", mode="before")
    @classmethod
    def _login_to_str(cls, v: object) -> str:
        # MetaTrader returns an int. Coerce ONCE, here, rather than making
        # every consumer downstream remember to.
        return str(v)


class PositionPayload(_Wire):
    ticket: str
    symbol: str
    side: Side
    volume: Decimal
    open_price: Decimal
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    opened_at: datetime
    unrealised: Decimal


class HealthPayload(_Wire):
    """Deliberately more than a boolean.

    `connected` means the terminal answers. `logged_in` means it has an
    account. `autotrading` means it will actually accept an order - without
    it every order is rejected with retcode 10027 while everything else looks
    perfectly healthy. Collapsing these into one flag is how that gets missed.
    """

    connected: bool
    logged_in: bool
    autotrading: bool
    login: str | None = None
    server: str | None = None
    terminal_build: int | None = None


class PlaceRequest(_Wire):
    """The validated order, plus the key that makes a retry safe."""

    order: dict[str, object] = Field(description="OrderValidated, JSON mode")
    idempotency_key: str = Field(min_length=8)


class FillPayload(_Wire):
    symbol: str
    side: Side
    volume: Decimal
    fill_price: Decimal
    expected_price: Decimal
    slippage_bps: float
    broker_order_id: str
    broker: str
    account_login: str
    fee: Decimal
    mode: ExecutionMode
    filled_at: datetime


class PlaceResponse(_Wire):
    fill: FillPayload
    replayed: bool = Field(
        default=False,
        description="True when this key was already filled and we returned the "
        "recorded answer rather than placing again.",
    )


class FlattenResponse(_Wire):
    fills: list[FillPayload]


class ErrorPayload(_Wire):
    """Errors carry a machine-readable kind.

    'Unreachable' and 'rejected' demand opposite responses - one is a
    staleness/demotion condition, the other is a decision the venue made - and
    a string message cannot be branched on reliably.
    """

    kind: str = Field(description="unavailable | rejected | mismatch | internal")
    detail: str
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest services/broker/tests/test_wire.py -q`
Expected: PASS, 4 passed

- [ ] **Step 5: Lint, type-check, commit**

```bash
uv run ruff check services/broker && uv run ruff format services/broker
uv run mypy services/broker/src
git add services/broker/src/danos_broker/wire.py services/broker/tests/test_wire.py
git commit -m "MT5 bridge: one wire format, shared by client and server"
```

---

### Task 2: Move FakeMt5 into an importable module

**Files:**
- Create: `services/broker/tests/fakes.py`
- Modify: `services/broker/tests/test_mt5.py` (delete the inline `FakeMt5`, import it instead)

**Interfaces:**
- Produces: `FakeMt5` — importable by `test_bridge_server.py` and `test_adapter_contract.py`

- [ ] **Step 1: Read the existing fake**

Run: `sed -n '1,120p' services/broker/tests/test_mt5.py`
Note its exact behaviour — the move must not change it.

- [ ] **Step 2: Create `fakes.py`**

Two additions beyond the move — `order_send_calls` and `connected` — because
the bridge-server tests assert on the MT5 call count and on `/health`.

```python
# services/broker/tests/fakes.py
"""Shared test doubles.

FakeMt5 lived inside test_mt5.py, which meant the bridge-server tests could
not use it without importing one test module from another. Moving it here
keeps ONE fake MetaTrader in the tree: two would drift, and the drift would be
invisible because each suite would keep passing against its own copy.
"""

from __future__ import annotations

from typing import Any


class _Obj:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class FakeMt5:
    """Stands in for the MetaTrader5 module. Every knob a test needs."""

    def __init__(self, *, login: int = 52983217) -> None:
        self.account_login = login
        self.initialized = False
        self.logged_in = False
        self.trade_allowed = True
        self.tick_available = True
        self.next_retcode = 10009
        self.sent: list[dict[str, Any]] = []
        self.open_positions: list[Any] = []
        self.shutdown_calls = 0
        self.init_ok = True
        self.login_ok = True
        # NEW: the bridge-server suite asserts on the CALL COUNT, because an
        # identical response is exactly what a double-send would also produce.
        self.order_send_calls = 0
        # NEW: /health reports `connected` separately from `logged_in`.
        self.connected = True

    def initialize(self, **kwargs: Any) -> bool:
        self.initialized = self.init_ok
        return self.init_ok

    def login(self, login: int, password: str, server: str) -> bool:
        self.logged_in = self.login_ok
        return self.login_ok

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def last_error(self) -> tuple[int, str]:
        return (-1, "fake error")

    def terminal_info(self) -> Any:
        return _Obj(trade_allowed=self.trade_allowed, connected=self.connected, build=4620)

    def account_info(self) -> Any:
        return _Obj(
            login=self.account_login,
            server="ICMarketsSC-Demo",
            currency="USD",
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            margin_free=10000.0,
        )

    def positions_get(self, **kwargs: Any) -> Any:
        return self.open_positions

    def symbol_info_tick(self, symbol: str) -> Any:
        return _Obj(bid=3349.5, ask=3350.5) if self.tick_available else None

    def symbol_info(self, symbol: str) -> Any:
        return _Obj(point=0.01)

    def order_send(self, request: dict[str, Any]) -> Any:
        self.order_send_calls += 1
        self.sent.append(request)
        return _Obj(
            retcode=self.next_retcode,
            price=request.get("price", 3350.5),
            volume=request.get("volume", 0.1),
            order=987654,
        )
```

- [ ] **Step 3: Import it in `test_mt5.py`**

Delete lines 22–91 of `services/broker/tests/test_mt5.py` (the `_Obj` and
`FakeMt5` class definitions) and add to the import block:

```python
from fakes import FakeMt5
```

`_Obj` moves with it. If any test in `test_mt5.py` constructs `_Obj` directly,
import that too: `from fakes import FakeMt5, _Obj`.

- [ ] **Step 4: Verify the existing suite is unchanged**

Run: `uv run pytest services/broker/tests/test_mt5.py -q`
Expected: PASS with the same count as before the move

- [ ] **Step 5: Commit**

```bash
git add services/broker/tests/fakes.py services/broker/tests/test_mt5.py
git commit -m "MT5 bridge: one FakeMt5, importable by more than one suite"
```

---

### Task 3: `Mt5RestBridge` read side

**Files:**
- Create: `services/broker/src/danos_broker/rest.py`
- Test: `services/broker/tests/test_rest_bridge.py`
- Modify: `services/broker/src/danos_broker/__init__.py`

**Interfaces:**
- Consumes: `wire.AccountPayload`, `wire.PositionPayload`, `wire.HealthPayload`, `wire.ErrorPayload`
- Produces: `Mt5RestBridge(base_url: str, *, token: str, expected_login: str, staleness_seconds: float = 120.0, client: httpx.AsyncClient | None = None)` with `connect()`, `close()`, `healthy()`, `account()`, `positions()`, `seconds_since_last_success` (property, `float`), `is_stale` (property, `bool`)

- [ ] **Step 1: Write the failing test**

```python
# services/broker/tests/test_rest_bridge.py
"""Mt5RestBridge, driven through httpx.MockTransport.

No network, no Wine, no terminal. Every test here drives a specific way the
bridge can misbehave, because the failure modes are the point: an adapter
that turns an unreachable venue into a plausible-looking answer is how a desk
trades on a broker it cannot actually see.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from danos_broker import AccountMismatchError, BrokerUnavailableError
from danos_broker.rest import Mt5RestBridge

TOKEN = "test-bridge-token-not-real"  # danos:allow-secret

ACCOUNT_BODY = {
    "login": "52983217",
    "server": "ICMarketsSC-Demo",
    "currency": "USD",
    "balance": "10000.00",
    "equity": "10000.00",
    "margin_used": "0",
    "margin_free": "10000.00",
}
HEALTH_BODY = {
    "connected": True,
    "logged_in": True,
    "autotrading": True,
    "login": "52983217",
    "server": "ICMarketsSC-Demo",
    "terminal_build": 4620,
}


def bridge(handler, *, expected_login: str = "52983217") -> Mt5RestBridge:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Mt5RestBridge(
        "http://bridge:8084", token=TOKEN, expected_login=expected_login, client=client
    )


def responder(routes: dict[str, object], *, status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(request.url.path)
        if body is None:
            return httpx.Response(404, json={"kind": "internal", "detail": "no route"})
        return httpx.Response(status, json=body)

    return handler


class TestReadSide:
    async def test_account_is_parsed(self) -> None:
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        info = await b.account()
        assert info.login == "52983217"
        assert info.balance == Decimal("10000.00")

    async def test_positions_are_parsed(self) -> None:
        body = [
            {
                "ticket": "1",
                "symbol": "XAUUSD",
                "side": "buy",
                "volume": "0.10",
                "open_price": "3350.00",
                "stop_loss": "3340.00",
                "take_profit": None,
                "opened_at": "2026-08-01T12:00:00Z",
                "unrealised": "-2.50",
            }
        ]
        b = bridge(responder({"/positions": body}))
        positions = await b.positions()
        assert len(positions) == 1
        assert positions[0].symbol == "XAUUSD"

    async def test_healthy_requires_autotrading(self) -> None:
        """Connected and logged in is NOT healthy. Without AutoTrading every
        order is rejected with retcode 10027 while the terminal looks perfect."""
        b = bridge(responder({"/health": {**HEALTH_BODY, "autotrading": False}}))
        assert await b.healthy() is False

    async def test_healthy_when_everything_is_on(self) -> None:
        b = bridge(responder({"/health": HEALTH_BODY}))
        assert await b.healthy() is True


class TestUnreachableIsNotRejected:
    async def test_a_transport_error_is_unavailable(self) -> None:
        """Unreachable is a staleness condition; rejected is a decision the
        venue made. They demand opposite responses, so they are distinct types."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host", request=request)

        with pytest.raises(BrokerUnavailableError):
            await bridge(handler).account()

    async def test_a_500_is_unavailable(self) -> None:
        b = bridge(responder({"/account": {"kind": "internal", "detail": "boom"}}, status=500))
        with pytest.raises(BrokerUnavailableError):
            await b.account()

    async def test_healthy_never_raises(self) -> None:
        """A health check that throws cannot be used to decide whether things
        are healthy."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        assert await bridge(handler).healthy() is False


class TestStaleness:
    async def test_a_fresh_bridge_is_stale_until_it_succeeds(self) -> None:
        """Never having heard from the bridge is not the same as hearing
        recently, but it warrants the same distrust."""
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        assert b.seconds_since_last_success == float("inf")
        assert b.is_stale

    async def test_a_successful_call_clears_staleness(self) -> None:
        b = bridge(responder({"/account": ACCOUNT_BODY}))
        await b.account()
        assert b.seconds_since_last_success < 5
        assert not b.is_stale

    async def test_a_failed_call_does_not_clear_staleness(self) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, json=ACCOUNT_BODY)
            raise httpx.ConnectError("down", request=request)

        b = bridge(handler)
        await b.account()
        first = b.seconds_since_last_success
        with pytest.raises(BrokerUnavailableError):
            await b.account()
        assert b.seconds_since_last_success >= first, "a failure must not look like contact"


class TestTheTokenIsNotLeaked:
    async def test_it_is_sent_as_a_bearer_header_only(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization", "")
            seen["url"] = str(request.url)
            return httpx.Response(200, json=ACCOUNT_BODY)

        await bridge(handler).account()
        assert seen["auth"] == f"Bearer {TOKEN}"
        assert TOKEN not in seen["url"], "never in a URL"

    async def test_the_token_is_absent_from_error_text(self) -> None:
        b = bridge(responder({"/account": {"kind": "internal", "detail": "x"}}, status=401))
        with pytest.raises(BrokerUnavailableError) as exc:
            await b.account()
        assert TOKEN not in str(exc.value)


class TestAccountBinding:
    async def test_the_wrong_account_is_refused(self) -> None:
        """The most dangerous failure available: an order filling on someone
        else's book is silent and is found on a statement weeks later."""
        b = bridge(responder({"/account": ACCOUNT_BODY}), expected_login="99999999")
        with pytest.raises(AccountMismatchError):
            await b.connect()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest services/broker/tests/test_rest_bridge.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'danos_broker.rest'`

- [ ] **Step 3: Write the implementation**

```python
# services/broker/src/danos_broker/rest.py
"""Mt5RestBridge: BrokerAdapter over HTTP.

Replaces RPyC. RPyC's allow_all_attrs is effectively remote code execution on
the process holding the broker credentials - tolerable only while the port is
unpublished, which stops being true the moment MT5 lives on another host.

This carries exactly the seven BrokerAdapter operations and nothing else. An
attacker who owns this wire can place an order, which is bad; they cannot read
the vault or pivot to the host, which is the difference that matters.

THE SAFETY RULES STAY ON THIS SIDE. AccountBoundBroker still rechecks the
login before every send. The bridge does not enforce its own account binding:
two implementations of the rule that matters most would drift, and the desk is
the one holding the mandate.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

import httpx
from danos_contracts.events import Fill, OrderValidated

from danos_broker.adapter import (
    AccountInfo,
    AccountMismatchError,
    BrokerError,
    BrokerUnavailableError,
    Position,
)
from danos_broker.wire import (
    AccountPayload,
    FlattenResponse,
    HealthPayload,
    PlaceRequest,
    PlaceResponse,
    PositionPayload,
)

log = logging.getLogger("danos.broker.rest")

TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class Mt5RestBridge:
    name = "mt5"

    def __init__(
        self,
        base_url: str,
        *,
        token: str,
        expected_login: str,
        staleness_seconds: float = 120.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not token.strip():
            # No unauthenticated mode, even on the compose-internal path. An
            # auth behaviour that differs between dev and prod means the
            # untested one is prod.
            msg = "Mt5RestBridge requires a bearer token"
            raise ValueError(msg)
        self._base = base_url.rstrip("/")
        self._token = token
        self.expected_login = str(expected_login)
        self._staleness_seconds = staleness_seconds
        self._client = client
        self._owns_client = client is None
        self._last_ok: float | None = None

    # ── staleness ───────────────────────────────────────────────────────────
    def _touch(self) -> None:
        self._last_ok = time.monotonic()

    @property
    def seconds_since_last_success(self) -> float:
        """inf when we have never heard from it. Never having made contact and
        having lost contact warrant the same distrust."""
        return float("inf") if self._last_ok is None else time.monotonic() - self._last_ok

    @property
    def is_stale(self) -> bool:
        return self.seconds_since_last_success > self._staleness_seconds

    # ── transport ───────────────────────────────────────────────────────────
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT)
        return self._client

    async def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            resp = await self._http().request(
                method,
                f"{self._base}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as exc:
            # Unreachable, NOT rejected. The desk demotes on the first and
            # records a decision on the second.
            msg = f"bridge unreachable at {self._base}{path}: {type(exc).__name__}"
            raise BrokerUnavailableError(msg) from exc

        if resp.status_code >= httpx.codes.BAD_REQUEST:
            # Status and path only. Some gateways echo the request - including
            # the Authorization header - back in the error body.
            kind = "unknown"
            try:
                kind = str(resp.json().get("kind", "unknown"))
            except ValueError:
                pass
            msg = f"bridge returned HTTP {resp.status_code} ({kind}) from {path}"
            if kind == "rejected":
                raise BrokerError(msg)
            raise BrokerUnavailableError(msg)

        self._touch()
        return resp.json()

    # ── BrokerAdapter ───────────────────────────────────────────────────────
    async def connect(self) -> None:
        health = HealthPayload.model_validate(await self._request("GET", "/health"))
        if not health.logged_in:
            msg = "MT5 terminal is not logged in"
            raise BrokerUnavailableError(msg)
        if not health.autotrading:
            msg = (
                "AutoTrading is OFF. Every order would be rejected with retcode "
                "10027 while everything else looks healthy."
            )
            raise BrokerUnavailableError(msg)

        info = await self.account()
        if info.login != self.expected_login:
            msg = (
                f"bridge is on account {info.login}, this adapter is bound to "
                f"{self.expected_login}. NOTHING was sent."
            )
            raise AccountMismatchError(msg)

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def healthy(self) -> bool:
        try:
            health = HealthPayload.model_validate(await self._request("GET", "/health"))
        except Exception:  # noqa: BLE001 - a health check that raises cannot report health
            log.warning("bridge health check failed", exc_info=True)
            return False
        return health.connected and health.logged_in and health.autotrading

    async def account(self) -> AccountInfo:
        p = AccountPayload.model_validate(await self._request("GET", "/account"))
        return AccountInfo(
            login=p.login,
            server=p.server,
            currency=p.currency,
            balance=p.balance,
            equity=p.equity,
            margin_used=p.margin_used,
            margin_free=p.margin_free,
        )

    async def positions(self) -> list[Position]:
        raw = await self._request("GET", "/positions")
        return [_to_position(PositionPayload.model_validate(item)) for item in raw]

    async def place(self, order: OrderValidated) -> Fill:
        raise NotImplementedError  # Task 4

    async def flatten_all(self) -> list[Fill]:
        raise NotImplementedError  # Task 4


def _to_position(p: PositionPayload) -> Position:
    return Position(
        ticket=p.ticket,
        symbol=p.symbol,
        side=p.side,
        volume=p.volume,
        open_price=p.open_price,
        stop_loss=p.stop_loss,
        take_profit=p.take_profit,
        opened_at=p.opened_at,
        unrealised=p.unrealised,
    )
```

- [ ] **Step 4: Export it**

In `services/broker/src/danos_broker/__init__.py`, add `from danos_broker.rest import Mt5RestBridge` and add `"Mt5RestBridge"` to `__all__` in alphabetical position.

- [ ] **Step 5: Run tests**

Run: `uv run pytest services/broker/tests/test_rest_bridge.py -q`
Expected: PASS, 12 passed

- [ ] **Step 6: Lint, type-check, commit**

```bash
uv run ruff check services/broker && uv run ruff format services/broker
uv run mypy services/broker/src
git add services/broker/src/danos_broker/rest.py services/broker/src/danos_broker/__init__.py services/broker/tests/test_rest_bridge.py
git commit -m "MT5 bridge: REST adapter read side, with staleness that starts distrustful"
```

---

### Task 4: `place` and `flatten_all`, with an idempotency key

**Files:**
- Modify: `services/broker/src/danos_broker/rest.py`
- Test: `services/broker/tests/test_rest_bridge.py`

**Interfaces:**
- Produces: `Mt5RestBridge.place(order: OrderValidated) -> Fill`, `Mt5RestBridge.flatten_all() -> list[Fill]`

- [ ] **Step 1: Write the failing test — append to `test_rest_bridge.py`**

```python
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated

FILL_BODY = {
    "fill": {
        "symbol": "XAUUSD",
        "side": "buy",
        "volume": "0.10",
        "fill_price": "3350.30",
        "expected_price": "3350.00",
        "slippage_bps": 0.9,
        "broker_order_id": "998877",
        "broker": "mt5:ICMarketsSC-Demo",
        "account_login": "52983217",
        "fee": "0.70",
        "mode": "demo",
        "filled_at": "2026-08-01T12:00:00Z",
    },
    "replayed": False,
}


def validated() -> OrderValidated:
    return OrderValidated(
        intent=OrderIntent(
            symbol="XAUUSD",
            asset_class=AssetClass.METAL,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            volume=Decimal("0.10"),
            stop_loss=Decimal("3340.00"),
            take_profit=Decimal("3370.00"),
            mode=ExecutionMode.DEMO,
            strategy="test",
            confidence=0.8,
        ),
        mandate_version=1,
        checks_passed=["symbol", "volume"],
    )


class TestPlace:
    async def test_a_fill_is_returned(self) -> None:
        b = bridge(responder({"/place": FILL_BODY}))
        fill = await b.place(validated())
        assert fill.broker_order_id == "998877"
        assert fill.fill_price == Decimal("3350.30")

    async def test_every_call_carries_an_idempotency_key(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.append(json.loads(request.content)["idempotency_key"])
            return httpx.Response(200, json=FILL_BODY)

        b = bridge(handler)
        await b.place(validated())
        await b.place(validated())
        assert len(seen) == 2
        assert all(len(k) >= 8 for k in seen)
        assert seen[0] != seen[1], "two distinct orders must not share a key"

    async def test_a_retry_reuses_the_same_key(self) -> None:
        """THE point of the key. A timeout leaves 'never arrived' and 'filled,
        reply lost' indistinguishable, and retrying blind doubles a position."""
        keys: list[str] = []
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            keys.append(json.loads(request.content)["idempotency_key"])
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json={**FILL_BODY, "replayed": True})

        b = bridge(handler)
        fill = await b.place(validated())
        assert calls["n"] == 2, "the timeout was retried once"
        assert keys[0] == keys[1], "the retry MUST reuse the key or it double-sends"
        assert fill.broker_order_id == "998877"

    async def test_a_rejection_is_not_retried(self) -> None:
        """A venue rejection is a decision, not a blip. Retrying it just asks
        the same question again and burns the rate limit."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(422, json={"kind": "rejected", "detail": "retcode 10027"})

        with pytest.raises(BrokerError):
            await bridge(handler).place(validated())
        assert calls["n"] == 1


class TestFlattenAll:
    async def test_it_returns_every_fill(self) -> None:
        b = bridge(responder({"/flatten_all": {"fills": [FILL_BODY["fill"]]}}))
        fills = await b.flatten_all()
        assert len(fills) == 1
        assert fills[0].symbol == "XAUUSD"
```

Add `BrokerError` to the imports at the top of the file.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest services/broker/tests/test_rest_bridge.py -k "Place or Flatten" -q`
Expected: FAIL — `NotImplementedError`

- [ ] **Step 3: Implement — replace the two stubs in `rest.py`**

```python
    async def place(self, order: OrderValidated) -> Fill:
        """Place one order. Retried at most once, ALWAYS with the same key.

        The key is generated here, by the caller, because the caller is what
        retries. A timeout leaves "never arrived" and "filled, reply lost"
        indistinguishable, and a blind retry doubles a position - so the second
        attempt carries the first attempt's key and the bridge replays the
        recorded fill instead of placing again.

        A process restart loses the key, and that is correct: after a restart
        the reconciliation gate is closed and the desk must re-read positions()
        before it sends anything at all.
        """
        key = new_id()
        body = PlaceRequest(
            order=order.model_dump(mode="json"), idempotency_key=key
        ).model_dump(mode="json")

        try:
            raw = await self._request("POST", "/place", body)
        except BrokerUnavailableError:
            # ONE retry, same key. Unreachable might mean the order landed.
            log.warning("place() did not answer; retrying ONCE with the same key")
            raw = await self._request("POST", "/place", body)

        resp = PlaceResponse.model_validate(raw)
        if resp.replayed:
            log.warning(
                "bridge replayed a recorded fill for %s - the first attempt DID land",
                order.intent.symbol,
            )
        return _to_fill(resp.fill)

    async def flatten_all(self) -> list[Fill]:
        resp = FlattenResponse.model_validate(await self._request("POST", "/flatten_all", {}))
        return [_to_fill(f) for f in resp.fills]
```

Add at module level:

```python
def _to_fill(p: FillPayload) -> Fill:
    return Fill(
        symbol=p.symbol,
        side=p.side,
        volume=p.volume,
        fill_price=p.fill_price,
        expected_price=p.expected_price,
        slippage_bps=p.slippage_bps,
        broker_order_id=p.broker_order_id,
        broker=p.broker,
        account_login=p.account_login,
        fee=p.fee,
        mode=p.mode,
        filled_at=p.filled_at,
    )
```

Add `FillPayload` to the `danos_broker.wire` import list and `from danos_contracts import new_id` to the imports.

- [ ] **Step 4: Run tests**

Run: `uv run pytest services/broker/tests/test_rest_bridge.py -q`
Expected: PASS, 18 passed

- [ ] **Step 5: Lint, type-check, commit**

```bash
uv run ruff check services/broker && uv run ruff format services/broker
uv run mypy services/broker/src
git add services/broker/src/danos_broker/rest.py services/broker/tests/test_rest_bridge.py
git commit -m "MT5 bridge: idempotent place, because a timeout is ambiguous"
```

---

### Task 5: The bridge server that runs inside Wine

**Files:**
- Create: `services/broker/mt5-bridge/bridge_server.py`
- Test: `services/broker/tests/test_bridge_server.py`

**Interfaces:**
- Consumes: `FakeMt5` from `fakes.py`, wire models from Task 1
- Produces: `create_bridge_app(mt5: Any, *, token: str, broker_label: str) -> FastAPI`

- [ ] **Step 1: Write the failing test**

```python
# services/broker/tests/test_bridge_server.py
"""The server that runs inside Wine, against FakeMt5.

Runs in CI with no terminal, no Wine and no network - which is the point of
having the MetaTrader calls behind one narrow surface.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "mt5-bridge"))

from bridge_server import create_bridge_app  # noqa: E402
from fakes import FakeMt5  # noqa: E402

TOKEN = "server-side-token-not-real"  # danos:allow-secret


def client(mt5: FakeMt5) -> httpx.AsyncClient:
    app = create_bridge_app(mt5, token=TOKEN, broker_label="mt5:TestBroker")
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    )


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


class TestAuth:
    async def test_no_token_is_refused(self) -> None:
        async with client(FakeMt5()) as c:
            assert (await c.get("/health")).status_code == 401

    async def test_a_wrong_token_is_refused(self) -> None:
        async with client(FakeMt5()) as c:
            resp = await c.get("/health", headers={"Authorization": "Bearer wrong"})
            assert resp.status_code == 401

    async def test_the_token_is_never_echoed(self) -> None:
        async with client(FakeMt5()) as c:
            resp = await c.get("/health", headers={"Authorization": "Bearer wrong"})
            assert TOKEN not in resp.text
            assert "wrong" not in resp.text


class TestHealth:
    async def test_it_reports_autotrading_separately(self) -> None:
        """Connected, logged in and able-to-trade are three different facts,
        and only the third decides whether an order will be accepted."""
        mt5 = FakeMt5()
        mt5.trade_allowed = False
        async with client(mt5) as c:
            body = (await c.get("/health", headers=auth())).json()
        assert body["connected"] is True
        assert body["autotrading"] is False


class TestPlaceIsIdempotent:
    async def test_a_repeated_key_does_not_reach_the_terminal_twice(self) -> None:
        """Asserted on the MT5 CALL COUNT, not the response. An identical
        response is exactly what a double-send would also produce."""
        mt5 = FakeMt5()
        body = {"order": _order_json(), "idempotency_key": "abcdefgh1234"}

        async with client(mt5) as c:
            first = await c.post("/place", json=body, headers=auth())
            second = await c.post("/place", json=body, headers=auth())

        assert first.status_code == 200
        assert second.status_code == 200
        assert mt5.order_send_calls == 1, "the second call MUST NOT have placed"
        assert second.json()["replayed"] is True
        assert first.json()["fill"] == second.json()["fill"]

    async def test_a_different_key_does_place_again(self) -> None:
        mt5 = FakeMt5()
        async with client(mt5) as c:
            await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "key-one-1234"},
                headers=auth(),
            )
            await c.post(
                "/place",
                json={"order": _order_json(), "idempotency_key": "key-two-1234"},
                headers=auth(),
            )
        assert mt5.order_send_calls == 2


def _order_json() -> dict:
    from decimal import Decimal

    from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
    from danos_contracts.events import OrderIntent, OrderValidated

    return OrderValidated(
        intent=OrderIntent(
            symbol="XAUUSD",
            asset_class=AssetClass.METAL,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            volume=Decimal("0.10"),
            stop_loss=Decimal("3340.00"),
            take_profit=Decimal("3370.00"),
            mode=ExecutionMode.DEMO,
            strategy="test",
            confidence=0.8,
        ),
        mandate_version=1,
        checks_passed=["symbol"],
    ).model_dump(mode="json")
```

Add `order_send_calls` (int, starts 0, incremented in `order_send`) and `trade_allowed` (bool, default True) to `FakeMt5` in `fakes.py` if they are not already present.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest services/broker/tests/test_bridge_server.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'bridge_server'`

- [ ] **Step 3: Write the implementation**

```python
# services/broker/mt5-bridge/bridge_server.py
"""The bridge, running INSIDE the Wine prefix beside terminal64.exe.

This is the only process in DanOS that imports MetaTrader5, and the only one
that has to be Windows Python. Everything upstream talks to it over seven HTTP
endpoints and never learns whether Wine is underneath - which is the whole of
the environment-agnosticism: Wine is a host detail, not an API difference.

WHY NOT RPyC ANY MORE: allow_all_attrs is remote code execution on the process
holding the broker credentials. Seven endpoints mean an attacker who owns this
wire can place an order - bad - but cannot read the vault or pivot to the host.

THE ACCOUNT GUARD IS NOT HERE. It lives on the DanOS side, in
AccountBoundBroker, and it stays there. Two implementations of the rule that
matters most would drift, and only one of them holds the mandate.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

log = logging.getLogger("danos.bridge")

MAGIC = 20260801
TRADE_RETCODE_DONE = 10009
IDEMPOTENCY_TTL_SECONDS = 24 * 3600

RETCODE_MEANINGS: dict[int, str] = {
    10004: "requote",
    10006: "request rejected",
    10013: "invalid request",
    10014: "invalid volume",
    10015: "invalid price",
    10016: "invalid stops",
    10018: "market closed",
    10019: "insufficient funds",
    10027: "AUTOTRADING DISABLED in the terminal",
}


def create_bridge_app(mt5: Any, *, token: str, broker_label: str) -> FastAPI:
    if not token.strip():
        msg = "the bridge refuses to serve without a token"
        raise ValueError(msg)

    app = FastAPI(title="DanOS MT5 bridge", version="0.1.0")
    # idempotency_key -> (recorded fill, monotonic timestamp)
    fills: dict[str, tuple[dict[str, Any], float]] = {}

    def require_token(authorization: str = Header(default="")) -> None:
        supplied = authorization.removeprefix("Bearer ").strip()
        # compare_digest, not ==: string comparison short-circuits on the first
        # differing byte and leaks the prefix through timing.
        if not supplied or not secrets.compare_digest(supplied, token):
            # No echo of what was supplied. An error body that quotes the bad
            # token puts it in the caller's logs.
            raise HTTPException(status_code=401, detail="bad or missing bearer token")

    guard = [Depends(require_token)]

    @app.get("/health", dependencies=guard)
    def health() -> dict[str, Any]:
        info = mt5.terminal_info()
        acct = mt5.account_info()
        return {
            "connected": bool(info and getattr(info, "connected", False)),
            "logged_in": acct is not None,
            # The one that actually decides whether an order will be accepted.
            "autotrading": bool(info and getattr(info, "trade_allowed", False)),
            "login": str(acct.login) if acct else None,
            "server": getattr(acct, "server", None) if acct else None,
            "terminal_build": getattr(info, "build", None) if info else None,
        }

    @app.post("/connect", dependencies=guard)
    def connect() -> dict[str, Any]:
        return health()

    @app.post("/close", dependencies=guard)
    def close() -> dict[str, str]:
        # The terminal stays up. Closing it here would mean a client restart
        # costs a manual login.
        return {"status": "ok"}

    @app.get("/account", dependencies=guard)
    def account() -> dict[str, Any]:
        acct = mt5.account_info()
        if acct is None:
            raise _unavailable("terminal is not logged in")
        return {
            "login": str(acct.login),
            "server": acct.server,
            "currency": acct.currency,
            "balance": str(acct.balance),
            "equity": str(acct.equity),
            "margin_used": str(getattr(acct, "margin", 0)),
            "margin_free": str(getattr(acct, "margin_free", 0)),
        }

    @app.get("/positions", dependencies=guard)
    def positions() -> list[dict[str, Any]]:
        raw = mt5.positions_get()
        if raw is None:
            return []
        return [
            {
                "ticket": str(p.ticket),
                "symbol": p.symbol,
                "side": "buy" if int(p.type) == 0 else "sell",
                "volume": str(p.volume),
                "open_price": str(p.price_open),
                "stop_loss": str(p.sl) if getattr(p, "sl", 0) else None,
                "take_profit": str(p.tp) if getattr(p, "tp", 0) else None,
                "opened_at": datetime.fromtimestamp(int(p.time), tz=UTC).isoformat(),
                "unrealised": str(getattr(p, "profit", 0)),
            }
            for p in raw
        ]

    @app.post("/place", dependencies=guard)
    def place(body: dict[str, Any]) -> dict[str, Any]:
        key = str(body.get("idempotency_key", ""))
        if len(key) < 8:
            raise HTTPException(status_code=400, detail="idempotency_key is required")

        _expire(fills)
        if key in fills:
            # The caller's first attempt DID land; its reply was lost. Replaying
            # the recorded answer is the whole reason this map exists.
            log.warning("replaying recorded fill for key %s", key[:8])
            return {"fill": fills[key][0], "replayed": True}

        intent = body["order"]["intent"]
        symbol = intent["symbol"]
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise _unavailable(f"no tick for {symbol}; is it in Market Watch?")

        is_buy = intent["side"] == "buy"
        price = float(tick.ask if is_buy else tick.bid)
        request = {
            "action": 1,  # TRADE_ACTION_DEAL
            "symbol": symbol,
            "volume": float(intent["volume"]),
            "type": 0 if is_buy else 1,
            "price": price,
            "sl": float(intent["stop_loss"]),
            "tp": float(intent["take_profit"]) if intent.get("take_profit") else 0.0,
            "deviation": 20,
            "magic": MAGIC,
            "comment": f"danos:{intent['strategy']}"[:31],  # MT5 truncates at 31
            "type_time": 0,
            "type_filling": 1,  # IOC - broader venue support than FOK
        }

        result = mt5.order_send(request)
        if result is None:
            code, text = mt5.last_error()
            raise _unavailable(f"order_send returned nothing: {code} {text}")

        retcode = int(result.retcode)
        if retcode != TRADE_RETCODE_DONE:
            meaning = RETCODE_MEANINGS.get(retcode, "unmapped retcode")
            # A venue rejection is a DECISION, not a blip: 'rejected' tells the
            # client not to retry.
            raise HTTPException(
                status_code=422,
                detail={"kind": "rejected", "detail": f"retcode {retcode} - {meaning}"},
            )

        acct = mt5.account_info()
        fill = {
            "symbol": symbol,
            "side": intent["side"],
            "volume": str(intent["volume"]),
            "fill_price": str(result.price),
            "expected_price": str(price),
            "slippage_bps": _slippage_bps(price, float(result.price), is_buy=is_buy),
            "broker_order_id": str(result.order),
            "broker": broker_label,
            "account_login": str(acct.login) if acct else "unknown",
            "fee": str(abs(Decimal(str(getattr(result, "comment_fee", 0) or 0)))),
            "mode": intent["mode"],
            "filled_at": datetime.now(UTC).isoformat(),
        }
        fills[key] = (fill, time.monotonic())
        return {"fill": fill, "replayed": False}

    @app.post("/flatten_all", dependencies=guard)
    def flatten_all() -> dict[str, Any]:
        closed: list[dict[str, Any]] = []
        for p in mt5.positions_get() or []:
            tick = mt5.symbol_info_tick(p.symbol)
            if tick is None:
                continue
            is_long = int(p.type) == 0
            result = mt5.order_send(
                {
                    "action": 1,
                    "position": int(p.ticket),
                    "symbol": p.symbol,
                    "volume": float(p.volume),
                    "type": 1 if is_long else 0,  # opposite side closes
                    "price": float(tick.bid if is_long else tick.ask),
                    "deviation": 20,
                    "magic": MAGIC,
                    "type_time": 0,
                    "type_filling": 1,
                }
            )
            if result is not None and int(result.retcode) == TRADE_RETCODE_DONE:
                acct = mt5.account_info()
                closed.append(
                    {
                        "symbol": p.symbol,
                        "side": "sell" if is_long else "buy",
                        "volume": str(p.volume),
                        "fill_price": str(result.price),
                        "expected_price": str(result.price),
                        "slippage_bps": 0.0,
                        "broker_order_id": str(result.order),
                        "broker": broker_label,
                        "account_login": str(acct.login) if acct else "unknown",
                        "fee": "0",
                        "mode": "demo",
                        "filled_at": datetime.now(UTC).isoformat(),
                    }
                )
        return {"fills": closed}

    @app.exception_handler(HTTPException)
    async def _errors(request: Any, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            return JSONResponse(status_code=exc.status_code, content=detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"kind": _kind_for(exc.status_code), "detail": str(detail)},
        )

    return app


def _kind_for(status: int) -> str:
    if status == 401:
        return "unauthorised"
    if status == 422:
        return "rejected"
    if status == 503:
        return "unavailable"
    return "internal"


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=detail)


def _slippage_bps(expected: float, actual: float, *, is_buy: bool) -> float:
    """Signed. Negative is in your favour, whichever way the trade points."""
    if expected == 0:
        return 0.0
    raw = (actual - expected) / expected * 10_000
    return round(raw if is_buy else -raw, 4)


def _expire(fills: dict[str, tuple[dict[str, Any], float]]) -> None:
    cutoff = time.monotonic() - IDEMPOTENCY_TTL_SECONDS
    for key in [k for k, (_, ts) in fills.items() if ts < cutoff]:
        del fills[key]


def main() -> None:  # pragma: no cover - the in-Wine entrypoint
    import MetaTrader5  # type: ignore[import-not-found]
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    token = os.environ.get("DANOS_MT5_TOKEN", "").strip()
    if not token:
        raise SystemExit("FATAL: DANOS_MT5_TOKEN is not set. The bridge will not serve.")
    if not MetaTrader5.initialize():
        raise SystemExit(f"FATAL: MetaTrader5.initialize() failed: {MetaTrader5.last_error()}")

    label = f"mt5:{os.environ.get('DANOS_MT5_SERVER', 'unknown')}"
    uvicorn.run(
        create_bridge_app(MetaTrader5, token=token, broker_label=label),
        # 0.0.0.0 inside the container is fine: the port is never published,
        # and on the Mac rig the listener is bound by compose/pf to Tailscale.
        host=os.environ.get("DANOS_BRIDGE_HOST", "0.0.0.0"),  # noqa: S104
        port=int(os.environ.get("DANOS_BRIDGE_PORT", "8084")),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest services/broker/tests/test_bridge_server.py -q`
Expected: PASS, 7 passed

- [ ] **Step 5: Lint, type-check, commit**

```bash
uv run ruff check services/broker && uv run ruff format services/broker
uv run mypy services/broker/tests/test_bridge_server.py
git add services/broker/mt5-bridge/bridge_server.py services/broker/tests/test_bridge_server.py services/broker/tests/fakes.py
git commit -m "MT5 bridge: the in-Wine server, seven endpoints and no RCE"
```

---

### Task 6: Adapter contract test

**Files:**
- Create: `services/broker/tests/test_adapter_contract.py`

**Interfaces:**
- Consumes: `ReplayBroker`, `Mt5RestBridge`, `create_bridge_app`

- [ ] **Step 1: Write the test**

```python
# services/broker/tests/test_adapter_contract.py
"""One assertion set, every adapter.

ReplayBroker and Mt5RestBridge are substituted for each other by config alone
(DANOS_BROKER). Nothing else in the system checks that they behave alike, so
this does: an adapter that satisfies the Protocol structurally but disagrees
about what `healthy()` means is a config flip away from production.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from danos_broker import BrokerAdapter, Mt5RestBridge, ReplayBroker, ReplayCosts
from danos_data.providers import Candle

sys.path.insert(0, str(Path(__file__).parents[1] / "mt5-bridge"))

from bridge_server import create_bridge_app  # noqa: E402
from fakes import FakeMt5  # noqa: E402

TOKEN = "contract-token-not-real"  # danos:allow-secret
T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def tape(n: int = 20) -> list[Candle]:
    px = Decimal("3350")
    return [
        Candle(
            ts=T0 + timedelta(minutes=5 * i),
            open=px,
            high=px + 3,
            low=px - 3,
            close=px,
            volume=Decimal(100),
        )
        for i in range(n)
    ]


async def make_replay() -> ReplayBroker:
    b = ReplayBroker(
        expected_login="REPLAY",
        default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
    )
    b.load_tape("XAUUSD", tape())
    await b.connect()
    return b


async def make_rest() -> Mt5RestBridge:
    app = create_bridge_app(FakeMt5(), token=TOKEN, broker_label="mt5:Test")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b")
    bridge = Mt5RestBridge(
        "http://b", token=TOKEN, expected_login="52983217", client=client
    )
    await bridge.connect()
    return bridge


BUILDERS = [pytest.param(make_replay, id="replay"), pytest.param(make_rest, id="rest")]


@pytest.mark.parametrize("build", BUILDERS)
class TestEveryAdapterAgrees:
    async def test_it_satisfies_the_protocol(self, build) -> None:
        adapter = await build()
        assert isinstance(adapter, BrokerAdapter)

    async def test_it_reports_a_name_and_a_bound_login(self, build) -> None:
        adapter = await build()
        assert adapter.name
        assert adapter.expected_login

    async def test_healthy_returns_a_bool_and_never_raises(self, build) -> None:
        adapter = await build()
        assert isinstance(await adapter.healthy(), bool)

    async def test_account_login_is_a_str(self, build) -> None:
        """MetaTrader hands back an int. Fill.account_login is a Pydantic str
        and rejects one, so the coercion must have happened at the boundary."""
        adapter = await build()
        info = await adapter.account()
        assert isinstance(info.login, str)

    async def test_positions_returns_a_list(self, build) -> None:
        adapter = await build()
        assert isinstance(await adapter.positions(), list)

    async def test_close_is_idempotent(self, build) -> None:
        adapter = await build()
        await adapter.close()
        await adapter.close()
```

- [ ] **Step 2: Run it**

Run: `uv run pytest services/broker/tests/test_adapter_contract.py -q`
Expected: PASS, 12 passed (6 assertions × 2 adapters)

- [ ] **Step 3: Commit**

```bash
uv run ruff check services/broker && uv run ruff format services/broker
git add services/broker/tests/test_adapter_contract.py
git commit -m "MT5 bridge: one contract, every adapter, so they cannot drift"
```

---

### Task 7: Wire `BRIDGE_STALENESS`

**Files:**
- Modify: `services/runner/src/danos_runner/pipeline.py`
- Test: `services/runner/tests/test_runner.py`

**Interfaces:**
- Consumes: `Mt5RestBridge.seconds_since_last_success`
- Produces: `Pipeline(..., broker=...)` keyword argument; `Pipeline` passes a real `bridge_staleness_seconds` to `desk.handle`

**Note:** `DeskService` stores the broker as `self._broker` and exposes no
public accessor. The pipeline therefore takes the broker as its **own**
constructor argument rather than reaching into the desk's privates — the
runner already builds the broker before the desk, so it has one to hand.

- [ ] **Step 1: Write the failing test — append to `test_runner.py`**

```python
class TestBridgeStalenessReachesTheDesk:
    async def test_a_silent_bridge_is_reported_not_retried(self, tmp_path: Path) -> None:
        """BRIDGE_STALENESS exists as a demotion trigger, the desk accepts
        bridge_staleness_seconds, the threshold is 120s - and every call site
        passed 0.0. A bridge that vanished produced no demotion at all."""
        pipeline, _, broker, _ = await build(tmp_path)

        seen: list[float] = []
        original = pipeline._desk.handle  # noqa: SLF001

        async def spy(consensus, **kwargs):
            seen.append(kwargs["bridge_staleness_seconds"])
            return await original(consensus, **kwargs)

        pipeline._desk.handle = spy  # type: ignore[method-assign]  # noqa: SLF001

        class SilentBroker:
            seconds_since_last_success = 999.0

        pipeline._broker = SilentBroker()  # noqa: SLF001
        await pipeline.tick(OPEN)

        assert seen, "the desk was never called"
        assert seen[0] == 999.0, "the desk must hear how long the bridge has been silent"

    async def test_a_broker_without_staleness_reports_zero(self, tmp_path: Path) -> None:
        """ReplayBroker has no staleness concept. Absent must read as fresh,
        not as infinitely stale, or replay would demote on every tick."""
        pipeline, _, _, _ = await build(tmp_path)
        result = await pipeline.tick(OPEN)
        assert result.traded == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest services/runner/tests/test_runner.py -k BridgeStaleness -q`
Expected: FAIL — `assert 0.0 == 999.0`

- [ ] **Step 3: Implement**

In `pipeline.py`, add `broker: object` to `Pipeline.__init__`'s keyword-only
arguments and store it after `self._desk = desk`:

```python
        # The object that knows how long the venue has been silent. Passed in
        # rather than read off the desk: DeskService keeps its broker private,
        # and the runner builds the broker first anyway.
        #
        # ReplayBroker has no staleness concept and reports 0.0, which is
        # correct - a replay is never stale.
        self._broker = broker
```

Update the two constructor call sites — `services/runner/src/danos_runner/__main__.py`
and `build()` in `services/runner/tests/test_runner.py` — to pass `broker=broker`.

Add the module-level helper:

```python
def _bridge_staleness(source: object) -> float:
    """How long the venue has been silent, or 0.0 if it cannot say.

    Absent must read as FRESH, not as infinitely stale: ReplayBroker has no
    staleness concept, and treating "cannot say" as "very stale" would demote
    the desk on every replay tick.
    """
    value = getattr(source, "seconds_since_last_success", 0.0)
    return 0.0 if value == float("inf") else float(value)
```

In `_submit`, replace the `bridge_staleness_seconds=0.0` argument with:

```python
            bridge_staleness_seconds=_bridge_staleness(self._broker),
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest services/runner/tests -q`
Expected: PASS, 18 passed

- [ ] **Step 5: Lint, type-check, commit**

```bash
uv run ruff check services/runner && uv run ruff format services/runner
uv run mypy services/runner/src
git add services/runner/src/danos_runner/pipeline.py services/runner/tests/test_runner.py
git commit -m "Wire BRIDGE_STALENESS: the trigger existed, nothing fed it"
```

---

### Task 8: `DANOS_BROKER` switch, Dockerfile, compose

**Files:**
- Modify: `services/runner/src/danos_runner/__main__.py`
- Modify: `services/broker/mt5-bridge/Dockerfile`
- Modify: `docker-compose.yml`
- Modify: `.env.example`

- [ ] **Step 1: Add the broker switch in `__main__.py`**

Replace the hard-coded `ReplayBroker` block with:

```python
    broker_kind = os.environ.get("DANOS_BROKER", "replay").strip().lower()
    if broker_kind == "mt5":
        from danos_broker import Mt5RestBridge

        login = (vault.get("mt5_login") or "").strip()
        token = (vault.get("mt5_bridge_token") or "").strip()
        if not login or not token:
            raise SystemExit(
                "FATAL: DANOS_BROKER=mt5 needs mt5_login and mt5_bridge_token in "
                "the vault. Refusing to start rather than falling back to replay - "
                "a runner that silently paper-trades when you asked for a live "
                "venue is worse than one that will not start."
            )
        broker = Mt5RestBridge(
            os.environ.get("DANOS_MT5_URL", "http://mt5-bridge:8084"),
            token=token,
            expected_login=login,
        )
        log.info("broker: MT5 bridge, account %s", login)
    elif broker_kind == "replay":
        broker = ReplayBroker(
            expected_login="REPLAY",
            default_costs=ReplayCosts(
                spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)
            ),
        )
        log.warning("broker: REPLAY (paper fills). No live venue is attached.")
    else:
        raise SystemExit(f"FATAL: unknown DANOS_BROKER {broker_kind!r}; use replay or mt5")

    await broker.connect()
```

Note: the vault is currently constructed *after* the broker. Move the `SecretStore` block above this one.

- [ ] **Step 2: Point the image at the HTTP server**

In `services/broker/mt5-bridge/Dockerfile`, add the new file beside the old one:

```dockerfile
COPY services/broker/mt5-bridge/bridge_server.py /opt/bridge_server.py
```

The bridge needs FastAPI **inside Wine**, alongside MetaTrader5. In
`entrypoint.sh`, extend the in-prefix pip install:

```bash
  wine "${WIN_PY}" -m pip install --no-warn-script-location --quiet \
      "numpy<2" MetaTrader5 fastapi "uvicorn[standard]" \
    || { log "FAILED: pip install inside wine"; exit 1; }
```

and replace the final line of `serve()`:

```bash
  exec wine "${WIN_PY}" /opt/bridge_server.py
```

The import verification already in `entrypoint.sh` must also cover the new
dependencies — a bridge that starts without FastAPI fails on the first request
rather than at boot:

```bash
  wine "${WIN_PY}" -c "import MetaTrader5, fastapi, uvicorn, numpy; \
    open(r'C:\\imports_ok.txt','w').write('ok')" || true
  [[ -f "${WINEPREFIX}/drive_c/imports_ok.txt" ]] \
    || { log "FAILED: imports missing inside the prefix"; exit 1; }
```

- [ ] **Step 3: Update compose**

In `docker-compose.yml`, in the `mt5-bridge` service, add to `environment`:

```yaml
      DANOS_MT5_TOKEN: ${DANOS_MT5_TOKEN:?set in .env - bootstrap.sh generates one}
      DANOS_BRIDGE_PORT: "8084"
```

Add a healthcheck that proves the terminal is usable, not just that the port answers:

```yaml
    healthcheck:
      # /health reports autotrading separately. A bridge whose terminal is
      # logged out answers this port perfectly well and cannot trade.
      test: ["CMD", "wine", "/wine/drive_c/Python311/python.exe", "-c",
             "import urllib.request,json,os,sys;
              r=urllib.request.Request('http://localhost:8084/health',
              headers={'Authorization':'Bearer '+os.environ['DANOS_MT5_TOKEN']});
              d=json.load(urllib.request.urlopen(r));
              sys.exit(0 if d['logged_in'] and d['autotrading'] else 1)"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 300s
```

**Do NOT add `8084` to the `ports:` block.** The bridge stays on the compose
network and is reached as `http://mt5-bridge:8084`. This is the spec's least
privilege by topology: an unpublished port has no ACL to misconfigure. The
existing `6080` noVNC mapping stays — the first login still needs it — and it
is already bound to `127.0.0.1`.

- [ ] **Step 4: Add env docs**

Append to `.env.example`:

```bash
# ── Broker ───────────────────────────────────────────────────────────────────
# replay = paper fills, no venue. mt5 = the REST bridge.
# There is no fallback: DANOS_BROKER=mt5 with an unconfigured vault refuses to
# start rather than silently paper-trading.
DANOS_BROKER=replay
DANOS_MT5_URL=http://mt5-bridge:8084

# Bearer token for the bridge. bootstrap.sh generates it; it is ALSO stored in
# the vault as mt5_bridge_token so the runner can read it.
DANOS_MT5_TOKEN=
```

Add `gen_password DANOS_MT5_TOKEN` to `scripts/bootstrap.sh` beside the existing calls.

- [ ] **Step 5: Verify**

```bash
DANOS_UNIVERSE=XAUUSD:5m docker compose --profile full config >/dev/null && echo "compose valid"
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy packages services strategies tests
```
Expected: compose valid; all tests pass; no lint or type errors.

- [ ] **Step 6: Commit**

```bash
git add services/runner/src/danos_runner/__main__.py services/broker/mt5-bridge/ docker-compose.yml .env.example scripts/bootstrap.sh
git commit -m "DANOS_BROKER selects the venue, and mt5 refuses to fall back to paper"
```

---

### Task 9: Mac smoke rig and runbook

**Files:**
- Create: `scripts/mt5-smoke.sh`
- Modify: `docs/MT5-BRIDGE-RUNBOOK.md`

- [ ] **Step 1: Write the smoke script**

```bash
#!/usr/bin/env bash
# Smoke the MT5 REST bridge against a REAL terminal.
#
# Run by hand, watched, on the Mac rig. Not for CI and not for the VPS: it
# places a real order on the IC Markets DEMO account and then flattens it.
#
# It checks the three things unit tests cannot: that a live terminal answers,
# that a real order round-trips, and that the account guard actually refuses a
# wrong login rather than merely claiming to.

set -euo pipefail

BRIDGE="${DANOS_MT5_URL:-http://127.0.0.1:8084}"
TOKEN="${DANOS_MT5_TOKEN:?set DANOS_MT5_TOKEN}"
SYMBOL="${1:-XAUUSD}"
export SMOKE_SYMBOL="$SYMBOL"
: "${DANOS_MT5_LOGIN:?set DANOS_MT5_LOGIN to the account this rig is bound to}"
GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; NC=$'\033[0m'

say() { printf '  %s\n' "$1"; }
ok()  { printf '  %s✓%s %s\n' "$GREEN" "$NC" "$1"; }
die() { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

curl_bridge() {
  curl -sS --max-time 30 -H "Authorization: Bearer ${TOKEN}" "$@"
}

echo ""
echo "MT5 bridge smoke  (${BRIDGE}, ${SYMBOL})"
echo "──────────────────────────────────────"

health=$(curl_bridge "${BRIDGE}/health") || die "bridge unreachable"
echo "$health" | grep -q '"logged_in":true'   || die "terminal is NOT logged in"
echo "$health" | grep -q '"autotrading":true' || die "AutoTrading is OFF - every order would be rejected with 10027"
ok "terminal logged in, AutoTrading on"

# Auth must actually be enforced, not merely configured.
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "${BRIDGE}/health" || true)
[[ "$code" == "401" ]] || die "an unauthenticated request returned ${code}, expected 401"
ok "unauthenticated requests are refused"

account=$(curl_bridge "${BRIDGE}/account") || die "cannot read the account"
login=$(echo "$account" | sed -n 's/.*"login":"\([^"]*\)".*/\1/p')
ok "account ${login}"

say ""
say "About to place ONE 0.01-lot ${SYMBOL} order on account ${login}."
say "This is a REAL order on a DEMO account."
read -r -p "  Continue? [y/N] " reply
[[ "$reply" == "y" ]] || { say "aborted"; exit 0; }

# The DanOS side owns the guard, so exercise it through the adapter rather than
# curl - that is the code path production uses.
uv run python - <<'PY' || die "the smoke order failed"
import asyncio, os, sys
from decimal import Decimal
sys.path[:0] = ["services/broker/src", "packages/contracts/src"]
from danos_broker import AccountMismatchError, Mt5RestBridge
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated

async def main() -> None:
    url, token = os.environ["DANOS_MT5_URL"], os.environ["DANOS_MT5_TOKEN"]
    login = os.environ["DANOS_MT5_LOGIN"]
    symbol = os.environ.get("SMOKE_SYMBOL", "XAUUSD")

    # The guard must REFUSE a wrong account, and refuse it before sending.
    wrong = Mt5RestBridge(url, token=token, expected_login="00000000")
    try:
        await wrong.connect()
    except AccountMismatchError:
        print("  guard refused the wrong account")
    else:
        raise SystemExit("  GUARD DID NOT FIRE on a wrong login")
    finally:
        await wrong.close()

    bridge = Mt5RestBridge(url, token=token, expected_login=login)
    await bridge.connect()

    # A REAL stop, derived from the live account currency balance? No - from the
    # market. A placeholder stop is rejected with retcode 10016 "invalid stops",
    # and an order that never reaches the venue proves nothing about the venue.
    # 1% below the current ask is far enough from spread to be accepted and
    # close enough to be obviously a test.
    import httpx as _httpx
    async with _httpx.AsyncClient() as probe:
        tick = await probe.get(
            f"{url}/tick/{symbol}", headers={"Authorization": f"Bearer {token}"}
        )
    ask = Decimal(str(tick.json()["ask"])) if tick.status_code == 200 else None
    if ask is None:
        raise SystemExit(
            f"  cannot read a tick for {symbol}; add it to Market Watch "
            f"(right-click -> Symbols -> Show)"
        )
    stop = (ask * Decimal("0.99")).quantize(Decimal("0.01"))
    print(f"  ask {ask}, stop {stop}")

    intent = OrderIntent(
        symbol=symbol, asset_class=AssetClass.METAL, side=Side.BUY,
        order_type=OrderType.MARKET, volume=Decimal("0.01"),
        stop_loss=stop, take_profit=None,
        mode=ExecutionMode.DEMO, strategy="smoke", confidence=0.5,
    )
    fill = await bridge.place(OrderValidated(intent=intent, mandate_version=1, checks_passed=["smoke"]))
    print(f"  filled {fill.volume} {fill.symbol} @ {fill.fill_price} (order {fill.broker_order_id})")
    closed = await bridge.flatten_all()
    print(f"  flattened {len(closed)} position(s)")
    await bridge.close()

asyncio.run(main())
PY

ok "order placed and flattened"
echo "──────────────────────────────────────"
printf '%sbridge is live%s\n\n' "$GREEN" "$NC"
```

This needs one endpoint the seven do not cover: `GET /tick/{symbol}`, so the
smoke rig can compute a stop the broker will actually accept. Add it to
`bridge_server.py` in this task — it is read-only and carries no order:

```python
    @app.get("/tick/{symbol}", dependencies=guard)
    def tick(symbol: str) -> dict[str, float]:
        """Read-only. Exists so the smoke rig can place a stop the venue will
        accept - a placeholder stop is rejected with retcode 10016 and proves
        nothing about the venue."""
        t = mt5.symbol_info_tick(symbol)
        if t is None:
            raise _unavailable(f"no tick for {symbol}; is it in Market Watch?")
        return {"bid": float(t.bid), "ask": float(t.ask)}
```

`Mt5RestBridge` does **not** get a `tick()` method. The desk never needs one,
and adding it to the adapter would widen `BrokerAdapter` past the seven
operations for the benefit of a script.

- [ ] **Step 2: Make it executable and shellcheck it**

```bash
chmod +x scripts/mt5-smoke.sh
bash -n scripts/mt5-smoke.sh && echo "syntax ok"
```

- [ ] **Step 3: Update the runbook**

In `docs/MT5-BRIDGE-RUNBOOK.md`, replace the "needs an x86_64 host" table with the corrected finding: the blocker is `qemu`, not ARM; MetaQuotes' own macOS app runs the terminal fine under Rosetta 2; the production target is the x86_64 VPS. Add a "Smoke the bridge" section pointing at `scripts/mt5-smoke.sh`.

- [ ] **Step 4: Commit**

```bash
git add scripts/mt5-smoke.sh docs/MT5-BRIDGE-RUNBOOK.md
git commit -m "MT5 bridge: a smoke rig that proves the guard fires, not just that it exists"
```

---

### Task 10: Retire RPyC

**Files:**
- Delete: `services/broker/mt5-bridge/rpyc_server.py`
- Delete: `services/broker/src/danos_broker/mt5.py`
- Modify: `services/broker/tests/test_mt5.py`, `services/broker/src/danos_broker/__init__.py`

**Do this task only after the smoke rig in Task 9 has completed a real order round-trip.** Two adapters both claiming to be "the MT5 one" is how the wrong one ships; one adapter that has never touched a real terminal is worse.

- [ ] **Step 1: Confirm the replacement works**

Run: `bash scripts/mt5-smoke.sh XAUUSD`
Expected: `bridge is live`

- [ ] **Step 2: Delete and re-point**

```bash
git rm services/broker/mt5-bridge/rpyc_server.py services/broker/src/danos_broker/mt5.py
```

Remove `Mt5Bridge`, `Mt5Credentials` and `Mt5Namespace` from `__init__.py`.
`RETCODE_MEANINGS` already moved into `bridge_server.py` in Task 5.

Delete `services/broker/tests/test_mt5.py` entirely. Its coverage is replaced:
retcode handling by `test_bridge_server.py`, the account guard by
`test_rest_bridge.py::TestAccountBinding`, and adapter substitutability by
`test_adapter_contract.py`. Keeping a suite for a deleted module is how a dead
import survives a deletion.

- [ ] **Step 3: Verify nothing referenced them**

```bash
grep -rn "Mt5Bridge\b\|rpyc" --include="*.py" --include="*.toml" --include="*.yml" . | grep -v '\.venv'
```
Expected: no matches outside this plan and the runbook's history section.

- [ ] **Step 4: Full suite**

```bash
uv run pytest -q && uv run ruff check . && uv run mypy packages services strategies tests
bash scripts/scan-secrets.sh
```
Expected: all pass, scan clean.

- [ ] **Step 5: Commit**

```bash
git commit -m "Retire RPyC: the replacement has placed a real order"
```
