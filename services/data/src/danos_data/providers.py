"""Data providers behind one Protocol.

    ┌──────────────┐
    │ MarketData   │  Protocol
    │  fetch_bars  │
    └──────┬───────┘
           │
     ┌─────┴─────┬──────────────┬──────────────┐
     ▼           ▼              ▼              ▼
  OpenBBHTTP  MT5Bridge     Replay         Fake
  (macro,     (PRIMARY for  (recorded      (tests)
   equities)   FX/metals,    tape)
               lands M2)

WHY OPENBB IS NOT THE PRIMARY SOURCE FOR WHAT YOU TRADE:

For intraday FX and metals, the broker you execute against is also the best
source of the bars you decide on. IC Markets' own tape is what your fills happen
against, so forecasting from a different vendor's ticks introduces a mismatch
between the data you reason about and the prices you actually get. The MT5 bridge
therefore becomes the primary provider at M2. OpenBB covers what MT5 does not:
macro series, news, and non-MT5 instruments.

WHY OPENBB IS OVER HTTP AND NEVER IMPORTED:

OpenBB is AGPL-3.0. DanOS talks to `openbb-api` in its own container and never
does `import openbb`. Process separation is the well-understood safe side of the
derivative-work line, it costs nothing because it is already the architecture,
and tests/test_architecture.py fails the build if anyone breaks it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

import httpx
from danos_contracts import AssetClass


class ProviderError(RuntimeError):
    """A provider failed. Never swallowed: a silent data gap becomes a silent
    forecast on stale bars, which becomes a signal nobody can explain."""


class Candle:
    __slots__ = ("close", "high", "low", "open", "ts", "volume")

    def __init__(
        self,
        ts: datetime,
        open: Decimal,  # noqa: A002
        high: Decimal,
        low: Decimal,
        close: Decimal,
        volume: Decimal = Decimal(0),
    ) -> None:
        self.ts = ts
        self.open = open
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume

    def __repr__(self) -> str:  # pragma: no cover
        return f"Candle({self.ts.isoformat()}, c={self.close})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Candle):
            return NotImplemented
        return (self.ts, self.open, self.high, self.low, self.close, self.volume) == (
            other.ts,
            other.open,
            other.high,
            other.low,
            other.close,
            other.volume,
        )


@runtime_checkable
class MarketData(Protocol):
    """Every source speaks this. Adding MT5 at M2 adds no new interface."""

    name: str

    async def fetch_bars(
        self, symbol: str, timeframe: str, limit: int
    ) -> list[Candle]:  # pragma: no cover - protocol
        ...

    async def healthy(self) -> bool:  # pragma: no cover - protocol
        ...


class OpenBBHTTPProvider:
    """Talks to `openbb-api` over HTTP. Never imports openbb."""

    name = "openbb"

    def __init__(self, base_url: str, timeout: float = 20.0) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = httpx.Timeout(timeout)

    async def healthy(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                resp = await client.get(f"{self._base}/")
        except httpx.HTTPError:
            return False
        return resp.status_code < httpx.codes.INTERNAL_SERVER_ERROR

    async def fetch_bars(self, symbol: str, timeframe: str, limit: int) -> list[Candle]:
        params = {"symbol": symbol, "interval": timeframe, "limit": str(limit)}
        url = f"{self._base}/api/v1/equity/price/historical"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                payload = resp.json()
        except httpx.HTTPError as exc:
            msg = f"openbb fetch failed for {symbol} {timeframe}: {type(exc).__name__}"
            raise ProviderError(msg) from exc

        rows = payload.get("results", payload if isinstance(payload, list) else [])
        return [_row_to_candle(r) for r in rows]


def _row_to_candle(row: dict[str, object]) -> Candle:
    def dec(key: str, *alts: str) -> Decimal:
        for k in (key, *alts):
            if row.get(k) is not None:
                return Decimal(str(row[k]))
        msg = f"row missing {key}: {sorted(row)}"
        raise ProviderError(msg)

    raw_ts = row.get("date") or row.get("timestamp") or row.get("ts")
    if raw_ts is None:
        msg = f"row has no timestamp: {sorted(row)}"
        raise ProviderError(msg)

    ts = datetime.fromisoformat(str(raw_ts)) if isinstance(raw_ts, str) else raw_ts
    return Candle(
        ts=ts,  # type: ignore[arg-type]
        open=dec("open"),
        high=dec("high"),
        low=dec("low"),
        close=dec("close"),
        volume=dec("volume") if row.get("volume") is not None else Decimal(0),
    )


class Mt5BridgeProvider:
    """Candles from the venue we execute on.

    THE FEED AND THE FILL COME FROM THE SAME PLACE, DELIBERATELY. A separate
    market-data vendor gives you bars that agree with your broker most of the
    time; the disagreements are the interesting ones, and they surface as
    slippage nobody can explain because the two sources are never compared. For
    a broker-executed FX strategy the broker IS the market.

    It also removes an entire service, a second set of credentials, and a
    vendor whose intraday FX coverage is the part of their free tier most
    likely to change without warning.

    Same Protocol as every other provider. The runner picks between them with
    one environment variable and no other code changes.
    """

    name = "mt5"

    def __init__(self, base_url: str, *, token: str, timeout: float = 20.0) -> None:
        if not token:
            # The bridge answers 401 without it, so an empty token would turn
            # every fetch into an auth failure reported as a data outage.
            msg = "Mt5BridgeProvider needs the bridge token"
            raise ProviderError(msg)
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = httpx.Timeout(timeout)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def healthy(self) -> bool:
        """Healthy means the terminal could actually serve bars.

        `logged_in` is checked, not just the status code. A bridge whose
        terminal is logged out answers its port perfectly well and returns
        nothing for every symbol - which reads as a quiet market.
        """
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                resp = await client.get(f"{self._base}/health", headers=self._headers)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError):
            return False
        return bool(payload.get("connected")) and bool(payload.get("logged_in"))

    async def fetch_bars(self, symbol: str, timeframe: str, limit: int) -> list[Candle]:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(
                    f"{self._base}/bars/{symbol}",
                    params={"timeframe": timeframe, "limit": str(limit)},
                    headers=self._headers,
                )
                resp.raise_for_status()
                rows = resp.json()
        except httpx.HTTPError as exc:
            msg = f"mt5 bridge fetch failed for {symbol} {timeframe}: {type(exc).__name__}"
            raise ProviderError(msg) from exc

        if not isinstance(rows, list):
            msg = f"mt5 bridge returned {type(rows).__name__}, expected a list of bars"
            raise ProviderError(msg)
        return [_bar_to_candle(r) for r in rows]


def _bar_to_candle(row: dict[str, object]) -> Candle:
    """Epoch seconds -> an AWARE UTC datetime.

    `fromtimestamp` without a tz returns a naive local time, and a naive
    timestamp compared against an aware one raises - or worse, silently shifts
    every candle by the host's offset when it does not.
    """
    raw = row.get("ts")
    if raw is None:
        msg = f"bar has no ts: {sorted(row)}"
        raise ProviderError(msg)
    try:
        ts = datetime.fromtimestamp(float(raw), tz=UTC)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        msg = f"bar has an unusable ts {raw!r}"
        raise ProviderError(msg) from exc

    def dec(key: str) -> Decimal:
        value = row.get(key)
        if value is None:
            msg = f"bar missing {key}: {sorted(row)}"
            raise ProviderError(msg)
        # str() first: Decimal(float) carries the binary representation, so a
        # close of 3355.20 becomes 3355.2000000000002 in the store.
        return Decimal(str(value))

    return Candle(
        ts=ts,
        open=dec("open"),
        high=dec("high"),
        low=dec("low"),
        close=dec("close"),
        volume=dec("volume") if row.get("volume") is not None else Decimal(0),
    )


class FakeProvider:
    """Deterministic provider for tests and the replay harness.

    Not a mock: it returns real Candle objects through the real Protocol, so a
    test that passes here exercises the same code path production does.
    """

    name = "fake"

    def __init__(self, bars: dict[tuple[str, str], list[Candle]] | None = None) -> None:
        self._bars = bars or {}
        self.calls: list[tuple[str, str, int]] = []
        self.fail_with: Exception | None = None
        self.is_healthy = True

    def load(self, symbol: str, timeframe: str, bars: list[Candle]) -> None:
        self._bars[(symbol, timeframe)] = bars

    async def healthy(self) -> bool:
        return self.is_healthy

    async def fetch_bars(self, symbol: str, timeframe: str, limit: int) -> list[Candle]:
        self.calls.append((symbol, timeframe, limit))
        if self.fail_with is not None:
            raise self.fail_with
        return self._bars.get((symbol, timeframe), [])[-limit:]


# ISO 4217 fiat codes an FX broker actually quotes. An ALLOWLIST, deliberately.
#
# A "six characters ending in USD" heuristic classifies ETHUSD as FX, and crypto
# walks straight into the pipeline. A denylist of crypto tickers would need
# updating forever and would still miss the next one. This set is closed and
# stable: anything not in it is not a currency pair, whatever it looks like.
FIAT_CURRENCIES: frozenset[str] = frozenset(
    {
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "CHF",
        "AUD",
        "NZD",
        "CAD",
        "SEK",
        "NOK",
        "DKK",
        "SGD",
        "HKD",
        "MXN",
        "ZAR",
        "TRY",
        "PLN",
        "CZK",
        "HUF",
        "CNH",
        "ILS",
        "THB",
    }
)

METAL_PREFIXES = ("XAU", "XAG", "XPT", "XPD")
INDEX_PREFIXES = ("US30", "US500", "NAS", "SPX", "GER", "UK100", "JP225", "AUS200", "HK50")
COMMODITY_PREFIXES = ("WTI", "BRENT", "XTI", "XBR", "XNG")


def infer_asset_class(symbol: str) -> AssetClass:
    """Classify an instrument. Anything unclassifiable is REFUSED, never guessed.

    Premise 6 is enforced here at the data layer. There is no crypto member on
    AssetClass, so a crypto instrument cannot be classified, and refusing the
    unclassifiable is what turns that absence into an actual barrier.
    """
    upper = symbol.upper().replace("/", "").replace("_", "")

    if upper.startswith(METAL_PREFIXES):
        return AssetClass.METAL
    if upper.startswith(INDEX_PREFIXES):
        return AssetClass.INDEX
    if upper.startswith(COMMODITY_PREFIXES):
        return AssetClass.COMMODITY

    # A currency pair requires BOTH halves to be real currencies. ETHUSD fails
    # on the first half, which is the whole point.
    if len(upper) == 6 and upper[:3] in FIAT_CURRENCIES and upper[3:] in FIAT_CURRENCIES:
        return AssetClass.FX

    msg = (
        f"cannot classify {symbol!r} into a supported AssetClass. "
        f"If this is a crypto instrument, that is deliberate: DanOS does not trade crypto."
    )
    raise ProviderError(msg)
