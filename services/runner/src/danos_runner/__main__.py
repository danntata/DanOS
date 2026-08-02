"""Runner entrypoint: wire the real adapters, then hand the clock the tick.

WHAT THIS REFUSES TO START WITHOUT, and why each one is fatal rather than a
warning:

    DANOS_DB_URL        no store means no snapshot to point at
    DANOS_UNIVERSE      an empty universe would tick forever doing nothing and
                        report perfect health while doing it
    a reconciled desk   the gate starts CLOSED; trading before we know what the
                        broker thinks we hold is how you double a position

Everything optional degrades LOUDLY instead: no council configured means
kronos-only consensus and a log line saying so, not a quiet half-decision.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from decimal import Decimal
from pathlib import Path

from danos_broker import BrokerAdapter, Mt5RestBridge, ReplayBroker, ReplayCosts
from danos_config import redaction
from danos_config.crypto import SecretStore
from danos_contracts import ExecutionMode, Mandate
from danos_data.bus import AuditedBus, RedisBus
from danos_data.service import DataService, SymbolSpec
from danos_data.store import TimescaleStore
from danos_decision import ModelPricing, RankingPolicy, TokenGovernor
from danos_decision.council import Council
from danos_decision.llm import LlmCouncil, load_llm_config
from danos_desk import (
    DemotionThresholds,
    DeskBelief,
    DeskRuntime,
    DeskService,
    ModeWAL,
    ReconciliationGate,
    build_notifier,
    reconcile,
)

from danos_runner.control import ControlLoop, PostgresControl
from danos_runner.forecast_client import HttpForecastClient
from danos_runner.pipeline import Pipeline, PipelineConfig
from danos_runner.projections import PostgresDebateStore, PostgresSpendStore
from danos_runner.scheduler import Scheduler

log = logging.getLogger("danos.runner")


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        msg = f"{name} is not set"
        raise SystemExit(f"FATAL: {msg}")
    return value


def _universe(provider: str) -> list[SymbolSpec]:
    """DANOS_UNIVERSE=XAUUSD:5m,EURUSD:5m

    An empty universe is refused rather than defaulted. A runner that ticks
    forever over zero symbols reports perfect health and does nothing, which is
    the most expensive kind of quiet.

    THE VENUE COMES FROM THE PROVIDER, not from a default. It was hardcoded to
    "openbb" and stayed there after the feed moved to MT5, so every stored
    snapshot claimed a venue its bars had not come from - a lie written into
    the permanent record, visible on the trace screen, and exactly the kind of
    metadata nobody checks until they are reconciling a bad fill.
    """
    raw = _require("DANOS_UNIVERSE")
    venue = os.environ.get("DANOS_VENUE", "") or provider
    specs: list[SymbolSpec] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        symbol, _, timeframe = entry.partition(":")
        specs.append(
            SymbolSpec(symbol=symbol.strip(), timeframe=(timeframe or "5m").strip(), venue=venue)
        )
    if not specs:
        raise SystemExit("FATAL: DANOS_UNIVERSE parsed to zero symbols")
    return specs


def _council(get: object) -> Council | None:
    """The council, or None. A HALF-configured provider raises rather than
    quietly running kronos-only - see load_llm_config."""
    from collections.abc import Callable
    from typing import cast

    config = load_llm_config(cast("Callable[[str], str | None]", get))
    if config is None:
        log.warning(
            "no LLM provider configured: every candidate will be kronos_only, "
            "and the mandate decides whether that trades"
        )
        return None
    log.info("council: %s / %s", config.provider, config.model)
    return LlmCouncil(config)


def _build_broker(vault: SecretStore) -> BrokerAdapter:
    """Pick the venue. NO FALLBACK, deliberately.

    `DANOS_BROKER=mt5` with an unconfigured vault raises rather than quietly
    dropping back to paper fills. A runner that silently paper-trades when you
    asked for a live venue reports healthy, produces plausible fills, and is
    discovered when a broker statement disagrees with the equity curve.
    """
    kind = os.environ.get("DANOS_BROKER", "replay").strip().lower()

    if kind == "mt5":
        login = (vault.get("mt5_login") or "").strip()
        token = (vault.get("mt5_bridge_token") or "").strip()
        missing = [n for n, v in (("mt5_login", login), ("mt5_bridge_token", token)) if not v]
        if missing:
            raise SystemExit(
                f"FATAL: DANOS_BROKER=mt5 needs {', '.join(missing)} in the vault. "
                f"Refusing to start rather than falling back to replay."
            )
        url = os.environ.get("DANOS_MT5_URL", "http://mt5-bridge:8084")
        log.info("broker: MT5 bridge at %s, account %s", url, login)
        return Mt5RestBridge(url, token=token, expected_login=login)

    if kind == "replay":
        log.warning("broker: REPLAY (paper fills). No live venue is attached.")
        return ReplayBroker(
            expected_login="REPLAY",
            default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
        )

    raise SystemExit(f"FATAL: unknown DANOS_BROKER {kind!r}; use 'replay' or 'mt5'")


async def main() -> int:
    logging.basicConfig(
        level=os.environ.get("DANOS_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # REDACTION BEFORE ANYTHING ELSE READS A SECRET.
    #
    # httpx logs the full request URL at INFO, and Telegram puts the bot token
    # in the URL PATH - that is their API design, not a choice here. So every
    # alert the desk pushes would have written the token into the container log
    # in plain text. The vault service installs this filter; the runner, which
    # is the process that actually sends the alerts, did not.
    #
    # httpx is also pinned to WARNING below. Two locks: the filter catches any
    # secret from any library, and silencing the request log removes the noise
    # that made the leak easy to miss in the first place.
    redaction.install(logging.getLogger())
    logging.getLogger("httpx").setLevel(logging.WARNING)

    dsn = _require("DANOS_DB_URL")
    redis_url = os.environ.get("DANOS_REDIS_URL", "redis://redis:6379/0")
    forecast_url = os.environ.get("DANOS_FORECAST_URL", "http://forecast:8083")
    # Read the provider FIRST: the universe records which venue its bars came
    # from, and it cannot be told after the fact.
    source = os.environ.get("DANOS_PROVIDER", "mt5").strip().lower()
    if os.environ.get("DANOS_USE_FAKE_PROVIDER") == "1":
        source = "fake"
    universe = _universe(source)

    store = TimescaleStore(dsn)
    await store.connect()
    redis = RedisBus(redis_url)
    await redis.connect()
    bus = AuditedBus(redis, store)

    # The provider. OpenBB in production; the fake only when explicitly asked
    # for, never as a fallback - a runner that silently trades synthetic bars is
    # worse than one that refuses to start.
    # THE VAULT FIRST. Both the broker and (with DANOS_PROVIDER=mt5) the data
    # feed take credentials out of it, so it has to exist before either.
    vault = SecretStore(
        Path(os.environ.get("DANOS_VAULT_DIR", "/data/vault")),
        Path(_require("DANOS_MASTER_KEY_FILE")).read_bytes(),
    )

    # Every secret the runner will hold, registered with the scrubber. Values
    # are matched LITERALLY, so a token appearing inside a URL, a traceback or
    # a third-party log line is caught wherever it surfaces.
    for name in ("telegram_bot_token", "mt5_bridge_token", "mt5_password", "llm_api_key"):
        redaction.SECRETS.track(vault.get(name))

    from danos_data.providers import FakeProvider, Mt5BridgeProvider, OpenBBHTTPProvider

    # DEFAULTS TO MT5, the venue we execute on. A separate market-data vendor
    # gives you bars that agree with your broker most of the time; the
    # disagreements are the interesting ones, and they surface as slippage
    # nobody can explain because the two sources are never compared.
    #
    # NO FALLBACK. A misconfigured provider raises rather than dropping to
    # synthetic bars - a runner that silently trades a sine wave reports
    # healthy the whole way.
    if source == "fake":
        log.warning("SYNTHETIC BARS, not market data - nothing here is tradeable")
        provider: object = FakeProvider()
    elif source == "mt5":
        token = (vault.get("mt5_bridge_token") or "").strip()
        if not token:
            raise SystemExit(
                "FATAL: DANOS_PROVIDER=mt5 needs mt5_bridge_token in the vault. "
                "Refusing to start rather than falling back to synthetic bars."
            )
        provider = Mt5BridgeProvider(
            os.environ.get("DANOS_MT5_URL", "http://mt5-bridge:8084"), token=token
        )
    elif source == "openbb":
        provider = OpenBBHTTPProvider(os.environ.get("DANOS_OPENBB_URL", "http://openbb:8000"))
    else:
        raise SystemExit(f"FATAL: unknown DANOS_PROVIDER={source!r}; use mt5, openbb or fake")

    data = DataService(
        provider=provider,  # type: ignore[arg-type]
        store=store,
        bus=bus,
        universe=universe,
        # The same flag reaches BOTH session checks. Turning off only the
        # scheduler's produces a cycle that is abandoned one layer down, which
        # looks like the flag not working.
        respect_sessions=os.environ.get("DANOS_RESPECT_SESSIONS", "1") != "0",
    )

    broker = _build_broker(vault)
    await broker.connect()

    gate = ReconciliationGate()
    gate.record(
        await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="runner_start")
    )

    desk = DeskService(
        broker=broker,
        bus=bus,
        mandate=_mandate(),
        runtime=DeskRuntime(
            mode=ExecutionMode[os.environ.get("DANOS_MODE", "SHADOW").upper()],
            equity=Decimal(os.environ.get("DANOS_EQUITY", "10000")),
            peak_equity=Decimal(os.environ.get("DANOS_EQUITY", "10000")),
        ),
        gate=gate,
        wal=ModeWAL(Path(os.environ.get("DANOS_RUNTIME_DIR", "/data/runtime")) / "mode.json"),
        thresholds=DemotionThresholds(
            daily_loss_cap=Decimal(os.environ.get("DANOS_DAILY_LOSS_CAP", "500")),
            drawdown_ceiling_pct=float(os.environ.get("DANOS_DRAWDOWN_PCT", "10")),
            slippage_baseline_bps=3.0,
            max_forecast_age_seconds=900.0,
        ),
        max_dispersion=float(os.environ.get("DANOS_MAX_DISPERSION", "0.10")),
        # Demotions and kill switches get pushed. Fills do not - they
        # belong on the dashboard, and a stream that pushes everything
        # is one you learn to ignore.
        notifier=build_notifier(vault.get),
    )

    governor = TokenGovernor(
        pricing=ModelPricing(
            input_per_mtok=Decimal(os.environ.get("DANOS_LLM_IN_PER_MTOK", "3")),
            output_per_mtok=Decimal(os.environ.get("DANOS_LLM_OUT_PER_MTOK", "15")),
        ),
        hard_cap_usd_per_day=Decimal(os.environ.get("DANOS_TOKEN_CAP_USD", "1.00")),
        per_debate_ceiling_usd=Decimal(os.environ.get("DANOS_DEBATE_CEILING_USD", "0.30")),
        typical_debate_cost_usd=Decimal(os.environ.get("DANOS_TYPICAL_DEBATE_USD", "0.05")),
    )

    # THE BUDGET, RESTORED BEFORE THE FIRST GRANT.
    #
    # The ledger lives in memory and this process builds a fresh governor on
    # every start, so without this a restart handed back a full daily cap. A
    # crash-looping runner could spend the budget once per restart, which is
    # not a cap at all - and this process crash-looped twice in one afternoon,
    # on a missing mandate and on a read-only vault mount.
    #
    # A read failure is FATAL rather than a warning. The failure mode of
    # continuing is "the circuit breaker is open and nobody knows", which is
    # precisely the state it exists to prevent.
    try:
        await governor.load(PostgresSpendStore(store.pool))
    except Exception as exc:
        raise SystemExit(
            f"FATAL: could not restore today's token spend ({type(exc).__name__}). "
            f"Refusing to start with a budget that may already be spent."
        ) from exc

    # THE COUNCIL'S SECOND EPISTEMOLOGY. Opt out explicitly with
    # DANOS_CONTEXT=none - and when you do, the desk keeps trading on bars but
    # can no longer veto on a divergence, because a council that sees only
    # Kronos's own numbers has no independent basis for one.
    from danos_data.providers import NoContextSource, OpenBBContextSource

    context_kind = os.environ.get("DANOS_CONTEXT", "openbb").strip().lower()
    if context_kind == "none":
        log.warning(
            "DANOS_CONTEXT=none - the council will see only Kronos output and "
            "CANNOT veto on divergence. Vetoes degrade to PARTIAL."
        )
        context_source: object = NoContextSource()
    elif context_kind == "openbb":
        context_source = OpenBBContextSource(
            os.environ.get("DANOS_OPENBB_URL", "http://openbb:6900")
        )
        log.info("market context: openbb")
    else:
        raise SystemExit(f"FATAL: unknown DANOS_CONTEXT={context_kind!r}; use openbb or none")

    pipeline = Pipeline(
        data=data,
        bus=bus,
        context_source=context_source,
        debates=PostgresDebateStore(store.pool),
        forecaster=HttpForecastClient(forecast_url),
        desk=desk,
        broker=broker,
        governor=governor,
        council=_council(vault.get),
        config=PipelineConfig(
            max_dispersion=float(os.environ.get("DANOS_MAX_DISPERSION", "0.10")),
            ranking=RankingPolicy(
                min_edge_score=float(os.environ.get("DANOS_MIN_EDGE", "0.10")),
                max_debates_per_cycle=int(os.environ.get("DANOS_MAX_DEBATES", "5")),
            ),
            horizon_bars=int(os.environ.get("DANOS_HORIZON_BARS", "12")),
            sample_count=int(os.environ.get("DANOS_SAMPLE_COUNT", "30")),
        ),
    )

    # A DRY RUN. Without these there is no way to exercise the pipeline except
    # to wait for the market to open, which means the first time the whole
    # chain runs is also the first time it matters. One pass against Friday's
    # closing bars proves data -> forecast -> council -> desk works, on a day
    # when a mistake costs nothing.
    respect_sessions = os.environ.get("DANOS_RESPECT_SESSIONS", "1") != "0"
    raw_passes = os.environ.get("DANOS_MAX_PASSES", "").strip()
    max_passes = int(raw_passes) if raw_passes else None

    if not respect_sessions:
        # LOUD, because this is the flag that lets the desk act outside a
        # session. Harmless in shadow, and not something to leave set.
        log.warning(
            "DANOS_RESPECT_SESSIONS=0 - the market-hours check is OFF. Bars may be "
            "stale and the desk will act on them if the mode permits sending."
        )
    if max_passes is not None:
        log.warning("DANOS_MAX_PASSES=%s - this is a bounded run, not a service", max_passes)

    scheduler = Scheduler(
        pipeline.tick,
        cadence_seconds=int(os.environ.get("DANOS_CADENCE_SECONDS", "900")),
        respect_sessions=respect_sessions,
    )

    # The control plane, on its OWN clock and its own task. Not folded into the
    # tick: the scheduler skips the tick entirely when the market is closed, so
    # a kill issued on a Saturday would sit unapplied until Monday - and the
    # tick cadence is 900s besides. A kill switch you wait fifteen minutes for
    # is a request, not a switch.
    control = ControlLoop(desk, PostgresControl(store.pool))

    # SIGTERM finishes the tick in flight rather than dropping it. Stopping
    # mid-cycle could leave a snapshot published with no decision recorded
    # against it - a gap that reads, months later, exactly like a decision we
    # cannot account for.
    def stop_everything() -> None:
        scheduler.request_stop()
        control.request_stop()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_everything)

    log.info(
        "runner up: %s symbols, %ss cadence, mode=%s",
        len(universe),
        scheduler._cadence,  # noqa: SLF001
        desk.runtime.mode.value,
    )
    control_task = asyncio.create_task(control.run(), name="control")
    try:
        stats = await scheduler.run(max_passes=max_passes)
    finally:
        # The control loop outlives the trading loop by a moment on purpose:
        # if the scheduler died on an exception, a kill sitting in the queue
        # should still be drained before the process goes.
        control.request_stop()
        with contextlib.suppress(asyncio.CancelledError):
            await control_task

    log.info(
        "runner stopped after %s ticks (%s failed, %s overran); "
        "control applied %s command(s), refused %s",
        stats.ticks,
        stats.failures,
        stats.overruns,
        control.stats.applied,
        control.stats.refused,
    )

    await redis.close()
    await store.close()
    return 0


def _mandate() -> Mandate:
    """Load the signed mandate from disk.

    NOT constructed from environment variables. The mandate is the L3 risk
    boundary; assembling it from a dozen env vars would mean a typo in a compose
    file silently widens the risk limits, and nothing would record that it had
    changed.
    """
    path = Path(os.environ.get("DANOS_MANDATE_FILE", "/data/runtime/mandate.json"))
    if not path.exists():
        raise SystemExit(
            f"FATAL: no mandate at {path}. The desk will not trade without an "
            f"explicit risk mandate; see docs for how to write one."
        )
    return Mandate.model_validate_json(path.read_text())


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
