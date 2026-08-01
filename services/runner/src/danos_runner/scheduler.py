"""The clock. Owns the cadence and nothing else.

Separated from the pipeline on purpose: `Pipeline.tick()` is a pure-ish
function of the world, and a test that wants to drive twelve ticks should not
have to wait twelve real cadences. Everything about WHEN lives here; everything
about WHAT lives next door.

    while running:
        market closed? ──► sleep until it opens (not the cadence - a closed
        │                  market re-checked every 15 minutes for two days is
        │                  ~200 pointless wakeups)
        ▼
        tick()
        │
        └─ took longer than the cadence? ──► WARN and start the next one
                                             immediately. Never queue ticks:
                                             a backlog of stale ticks is worse
                                             than a skipped one.

A TICK THAT RAISES DOES NOT KILL THE LOOP. An unhandled error in one cycle is a
bad cycle, not a dead desk - but it IS counted, and consecutive failures
escalate the log level, because a loop that fails silently every tick forever
looks exactly like a loop that is working.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from danos_data.sessions import current_session, is_market_open, seconds_until_open

from danos_runner.pipeline import TickResult

log = logging.getLogger("danos.runner.scheduler")

# Consecutive failing ticks before this stops being noise and starts being an
# outage worth waking someone for.
ESCALATE_AFTER = 3

# Never sleep longer than this even when the market is shut, so config changes
# and shutdown signals are noticed within a reasonable window.
MAX_SLEEP_SECONDS = 900


@dataclass(slots=True)
class SchedulerStats:
    ticks: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    overruns: int = 0
    skipped_closed: int = 0
    last_result: TickResult | None = None
    last_error: str | None = None
    history: list[str] = field(default_factory=list)


class Scheduler:
    def __init__(
        self,
        tick: Callable[[], Awaitable[TickResult]],
        *,
        cadence_seconds: int = 900,
        respect_sessions: bool = True,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if cadence_seconds <= 0:
            msg = "cadence_seconds must be positive"
            raise ValueError(msg)
        self._tick = tick
        self._cadence = cadence_seconds
        self._respect_sessions = respect_sessions
        # Injected so tests drive twelve ticks in milliseconds rather than
        # three hours, and so a test can assert on what we SLEPT for.
        self._sleep = sleeper or asyncio.sleep
        self._now = clock or (lambda: datetime.now(UTC))
        self.stats = SchedulerStats()
        self._stopping = asyncio.Event()

    def request_stop(self) -> None:
        """Finish the tick in flight, then stop. Never mid-cycle.

        Stopping between stages could leave a snapshot written and published
        with no decision ever recorded against it - a gap in the audit story
        that looks, months later, exactly like a decision we cannot account for.
        """
        self._stopping.set()

    async def run(self, *, max_passes: int | None = None) -> SchedulerStats:
        """Loop until stopped.

        `max_passes` bounds LOOP PASSES, not successful ticks, and that
        distinction is load-bearing. Bounding on ticks alone lets a closed
        market spin forever: the market-closed branch never increments the tick
        count, so the bound is never reached, and with a fake sleeper it becomes
        a hot loop. Counting passes means every path through the loop makes
        progress toward termination.

        Production passes None; tests and one-shot runs pass a number.
        """
        passes = 0

        def finished() -> bool:
            return max_passes is not None and passes >= max_passes

        while not self._stopping.is_set():
            if finished():
                break
            passes += 1

            now = self._now()
            if self._respect_sessions and not is_market_open(now):
                wait = min(seconds_until_open(now), MAX_SLEEP_SECONDS)
                self.stats.skipped_closed += 1
                if finished():
                    # Do not sleep out the clock on the way to returning. See
                    # the trailing sleep below for what this cost.
                    break
                log.info("market closed (%s); sleeping %ss", current_session(now).value, wait)
                await self._interruptible_sleep(wait)
                continue

            started = self._now()
            await self._run_one()
            elapsed = (self._now() - started).total_seconds()

            if elapsed >= self._cadence:
                # NOT queued. Sleeping zero and going again keeps the desk on
                # the freshest data; a backlog of stale ticks would have it
                # acting on windows that closed twenty minutes ago.
                self.stats.overruns += 1
                log.warning(
                    "tick took %.1fs against a %ss cadence - running the next one now, "
                    "not queueing. If this persists the box is too small for the universe.",
                    elapsed,
                    self._cadence,
                )
                continue

            # THE BOUND IS CHECKED AT THE TOP OF THE LOOP AND THE SLEEP IS AT
            # THE BOTTOM, so without this a bounded run sleeps a full cadence
            # AFTER its last pass before noticing it is done. A one-pass dry
            # run took fifteen minutes to exit, sitting at zero CPU, looking
            # exactly like a hang.
            #
            # `request_stop` was unaffected - _interruptible_sleep wakes on it -
            # so production shutdown always worked and nothing pointed at this.
            if finished():
                break

            await self._interruptible_sleep(self._cadence - elapsed)

        return self.stats

    async def _run_one(self) -> None:
        self.stats.ticks += 1
        try:
            result = await self._tick()
        except Exception as exc:  # noqa: BLE001 - one bad cycle is not a dead desk
            self.stats.failures += 1
            self.stats.consecutive_failures += 1
            self.stats.last_error = f"{type(exc).__name__}: {exc}"
            self.stats.history.append(f"tick {self.stats.ticks}: RAISED {type(exc).__name__}")
            if self.stats.consecutive_failures >= ESCALATE_AFTER:
                log.error(
                    "%s consecutive ticks have failed - this is an outage, not a bad cycle",
                    self.stats.consecutive_failures,
                    exc_info=exc,
                )
            else:
                log.exception("tick failed")
            return

        self.stats.consecutive_failures = 0
        self.stats.last_result = result
        self.stats.history.append(f"tick {self.stats.ticks}: {result.summary()}")
        if result.completed:
            log.info("%s", result.summary())
        else:
            # An abandoned tick is a normal, reportable outcome (closed market,
            # shed cycle, no forecasts) - but it must not read as a clean run.
            log.warning("%s", result.summary())

    async def _interruptible_sleep(self, seconds: float) -> None:
        """Sleep via the INJECTED sleeper, but wake immediately on stop.

        Both halves matter. A 15-minute sleep that ignores SIGTERM makes every
        deploy look like a hang. And an implementation that waits on the stop
        event with a timeout instead of calling `self._sleep` ignores the
        injected sleeper entirely - which is exactly the bug this replaced:
        every scheduler test sat through a real 900-second wait, so the suite
        hung rather than failed.
        """
        if seconds <= 0 or self._stopping.is_set():
            return

        sleeping = asyncio.ensure_future(self._sleep(seconds))
        stopping = asyncio.ensure_future(self._stopping.wait())
        try:
            await asyncio.wait({sleeping, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeping, stopping):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
