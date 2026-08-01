"""Talking to the forecast container.

The runner is deliberately light - no torch, no model, a few megabytes - so it
asks the forecast service over HTTP and passes a SNAPSHOT ID rather than bars.
Pointers, not cargo: 500 candles per symbol per tick would be megabytes of JSON,
and it would let the caller decide which window was forecast, so two services
could quietly disagree about what "the window" meant.

ONE FAILURE MODE, DELIBERATELY: `ForecastUnavailable`. A timeout, a 422, a
connection refused and a malformed body are different diagnoses but the same
instruction to the caller - this symbol has no forecast this tick, treat it as
stale. What must NEVER happen is any of them turning into a forecast-shaped
object with plausible defaults, because the desk sizes on those numbers.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

import httpx
from danos_contracts.events import KronosForecast
from pydantic import ValidationError

log = logging.getLogger("danos.runner.forecast")

TIMEOUT = httpx.Timeout(120.0, connect=5.0)


class ForecastUnavailable(RuntimeError):  # noqa: N818 - "Error" suffix would read worse here
    """No forecast for this symbol this tick. NOT a neutral forecast."""


@runtime_checkable
class ForecastClient(Protocol):
    async def forecast(  # pragma: no cover - protocol
        self,
        *,
        snapshot_id: str,
        symbol: str,
        timeframe: str,
        horizon_bars: int,
        sample_count: int,
        trace_id: str,
    ) -> KronosForecast: ...


class HttpForecastClient:
    def __init__(self, base_url: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._url = base_url.rstrip("/") + "/forecast"
        self._client = client

    async def forecast(
        self,
        *,
        snapshot_id: str,
        symbol: str,
        timeframe: str,
        horizon_bars: int,
        sample_count: int,
        trace_id: str,
    ) -> KronosForecast:
        payload = {
            "snapshot_id": snapshot_id,
            "symbol": symbol,
            "timeframe": timeframe,
            "horizon_bars": horizon_bars,
            "sample_count": sample_count,
            # THE CALLER'S TRACE, carried across the process boundary. The
            # forecast service used to mint its own, which is how one decision
            # ended up with a different trace id at every stage.
            "trace_id": trace_id,
        }
        try:
            if self._client is not None:
                resp = await self._client.post(self._url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                    resp = await client.post(self._url, json=payload)
        except httpx.TimeoutException as exc:
            msg = f"forecast timed out after {TIMEOUT.read}s"
            raise ForecastUnavailable(msg) from exc
        except httpx.HTTPError as exc:
            msg = f"forecast transport error: {type(exc).__name__}"
            raise ForecastUnavailable(msg) from exc

        if resp.status_code != httpx.codes.OK:
            # 422 is the service saying it produced no forecast and already
            # published the staleness. Any other code is an outage. Both mean
            # the same thing here.
            msg = f"forecast service returned HTTP {resp.status_code}"
            raise ForecastUnavailable(msg)

        try:
            body: dict[str, Any] = resp.json()
        except ValueError as exc:
            msg = "forecast response was not JSON"
            raise ForecastUnavailable(msg) from exc

        try:
            return KronosForecast.model_validate(body)
        except ValidationError as exc:
            # A body that does not validate is NOT coerced into something
            # close enough. The desk sizes positions on these numbers.
            msg = f"forecast response failed contract validation: {exc.error_count()} error(s)"
            raise ForecastUnavailable(msg) from exc
