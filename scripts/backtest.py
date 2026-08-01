#!/usr/bin/env python
"""Run a backtest over a synthetic or stored tape.

    uv run python scripts/backtest.py --bars 2000 --symbol XAUUSD

WHAT THIS IS FOR: producing real numbers about the decision path before any
money or any VPS is involved. It runs the SAME Pipeline the live desk runs, so
"0 trades, the mandate refused them all" is a genuine finding rather than a
broken harness.

The synthetic tape is a random walk with configurable drift. It exists to
exercise the plumbing and to show what the metrics look like - NOT to suggest
the strategy works. A random walk has no edge, and if a backtest over one
reports an edge, the harness is broken and that is exactly what you want to
find out here rather than later.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(p) for p in (_SRC / "services").glob("*/src")] + [
    str(_SRC / "packages" / "contracts" / "src")
]

from danos_broker import ReplayBroker, ReplayCosts  # noqa: E402
from danos_contracts import (  # noqa: E402
    AssetClass,
    ExecutionMode,
    Mandate,
    SymbolRule,
)
from danos_contracts.events import KronosForecast  # noqa: E402
from danos_data.ports import FakeBus, FakeStore  # noqa: E402
from danos_data.providers import Candle  # noqa: E402
from danos_data.service import DataService, SymbolSpec  # noqa: E402
from danos_decision import (  # noqa: E402
    FakeCouncil,
    ModelPricing,
    RankingPolicy,
    TokenGovernor,
)
from danos_desk import (  # noqa: E402
    DemotionThresholds,
    DeskBelief,
    DeskRuntime,
    DeskService,
    ModeWAL,
    ReconciliationGate,
    reconcile,
)
from danos_runner import (  # noqa: E402
    BacktestConfig,
    Pipeline,
    PipelineConfig,
    WindowedProvider,
    run_backtest,
)

log = logging.getLogger("backtest")


def random_walk(n: int, *, seed: int, drift: float, start: str = "3350") -> list[Candle]:
    """A tape with NO EDGE by construction.

    If the harness reports a profitable strategy over this, the harness is
    wrong. That is the most useful thing a synthetic tape can tell you.
    """
    # noqa S311: this is a SEEDED tape generator, not a source of keys. A
    # reproducible backtest needs a reproducible walk.
    rng = random.Random(seed)  # noqa: S311
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    px = float(start)
    out: list[Candle] = []
    for i in range(n):
        px = max(1.0, px + rng.gauss(drift, 2.0))
        hi = px + abs(rng.gauss(0, 1.5))
        lo = px - abs(rng.gauss(0, 1.5))
        out.append(
            Candle(
                ts=t0 + timedelta(minutes=5 * i),
                open=Decimal(f"{px:.2f}"),
                high=Decimal(f"{hi:.2f}"),
                low=Decimal(f"{lo:.2f}"),
                close=Decimal(f"{px:.2f}"),
                volume=Decimal(100),
            )
        )
    return out


class StubForecaster:
    """Forecasts derived from the visible window only.

    Deliberately simple and deliberately NOT clairvoyant: direction comes from
    the slope of the bars the window already exposed. A stub that peeked would
    make every number here meaningless.
    """

    def __init__(self, provider: WindowedProvider) -> None:
        self._provider = provider

    async def forecast(
        self,
        *,
        snapshot_id: str,
        symbol: str,
        timeframe: str,
        horizon_bars: int,
        sample_count: int,
    ) -> KronosForecast:
        bars = await self._provider.fetch_bars(symbol, timeframe, 60)
        if len(bars) < 10:
            from danos_runner import ForecastUnavailable

            msg = f"{symbol}: window too short to forecast"
            raise ForecastUnavailable(msg)

        closes = [float(b.close) for b in bars]
        lookback = min(30, len(closes) - 1)
        ref = closes[-1 - lookback]
        # Fractional move over the lookback, projected forward to the horizon.
        # Scaled to land in the same range real Kronos edge scores occupy
        # (~0.1-1.0); a stub whose scores sit at 0.005 is silently filtered out
        # by the ranker's edge floor and the backtest reports zero trades that
        # look like a correct refusal.
        slope = (closes[-1] - ref) / max(abs(ref), 1e-9)
        projected_move_pct = slope * (horizon_bars / lookback) * 100.0

        # tanh saturates instead of clipping, so a strong trend reads as strong
        # rather than pegging at the clamp for everything above a threshold.
        prob_up = 0.5 + math.tanh(slope * 120.0) / 2.0
        prob_up = min(0.97, max(0.03, prob_up))

        last = Decimal(f"{closes[-1]:.2f}")
        band = Decimal(f"{max(4.0, abs(projected_move_pct) * float(closes[-1]) / 100.0):.2f}")

        return KronosForecast(
            snapshot_id=snapshot_id,
            symbol=symbol,
            model="stub-slope",
            horizon_bars=horizon_bars,
            sample_count=sample_count,
            p10=last - band,
            p50=last,
            p90=last + band,
            low_p05=last - band * 2,
            high_p95=last + band * 2,
            direction_prob_up=prob_up,
            expected_move_pct=projected_move_pct,
            dispersion=0.02,
            # Same shape as Forecast.edge_score: |move| x confidence / (1+disp)
            edge_score=abs(projected_move_pct) * (abs(prob_up - 0.5) * 2) / 1.02,
            latency_ms=1,
        )


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bars", type=int, default=2000)
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--warmup", type=int, default=200)
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--drift", type=float, default=0.0, help="0.0 = no edge, by design")
    ap.add_argument(
        "--min-edge",
        type=float,
        default=0.03,
        help="ranker edge floor. Below it a candidate is never debated.",
    )
    ap.add_argument("--balance", type=Decimal, default=Decimal(10_000))
    ap.add_argument(
        "--mode",
        default="demo",
        help="execution mode. Must be demo or higher: shadow and paper never "
        "emit broker packets, so a backtest in those modes measures nothing.",
    )
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    # REFUSE rather than produce an empty report. shadow and paper deliberately
    # never touch a broker, so a backtest in either is guaranteed to report
    # zero trades - and "0 trades" reads as "the strategy found nothing" rather
    # than "this could not have traded at all". Against the ReplayBroker
    # nothing real is at risk; DEMO is the lowest mode that routes an order.
    mode = ExecutionMode[args.mode.upper()]
    if not mode.sends_broker_packets:
        ap.error(
            f"--mode {args.mode} never emits broker packets, so this backtest "
            f"would report 0 trades no matter what the strategy did. Use demo "
            f"or higher (the broker here is the replay harness)."
        )

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    bars = random_walk(args.bars, seed=args.seed, drift=args.drift)
    tapes = {args.symbol: bars}

    provider = WindowedProvider(tapes, warmup=args.warmup)
    store, bus = FakeStore(), FakeBus()
    data = DataService(
        provider=provider,  # type: ignore[arg-type]
        store=store,
        bus=bus,
        universe=[SymbolSpec(symbol=args.symbol, timeframe="5m", venue="backtest")],
    )

    # COSTS ARE NOT OPTIONAL. A backtest without spread and commission is a
    # fantasy with a decimal point.
    broker = ReplayBroker(
        expected_login="REPLAY",
        starting_balance=args.balance,
        default_costs=ReplayCosts(spread_points=Decimal("0.30"), commission_per_lot=Decimal(7)),
    )
    broker.load_tape(args.symbol, bars)
    for _ in range(args.warmup):
        broker.advance(args.symbol)
    await broker.connect()

    gate = ReconciliationGate()
    gate.record(await reconcile(broker, DeskBelief(positions=(), balance=None), trigger="backtest"))

    asset = AssetClass.METAL if args.symbol.startswith("XAU") else AssetClass.FX
    desk = DeskService(
        broker=broker,
        bus=bus,
        mandate=Mandate(
            version=1,
            expires_at=datetime.now(UTC) + timedelta(days=3650),
            symbols=[SymbolRule(symbol=args.symbol, asset_class=asset, max_volume=Decimal("0.50"))],
            max_risk_pct_per_trade=1.0,
            daily_loss_cap=args.balance / 10,
            max_open_exposure=args.balance * 5,
            max_open_positions=3,
            max_orders_per_hour=1000,
            drawdown_ceiling_pct=50.0,
            accept_kronos_only=True,
        ),
        runtime=DeskRuntime(mode=mode, equity=args.balance, peak_equity=args.balance),
        gate=gate,
        wal=ModeWAL(Path("/tmp/danos-backtest-mode.json")),  # noqa: S108
        thresholds=DemotionThresholds(
            daily_loss_cap=args.balance / 10,
            drawdown_ceiling_pct=50.0,
            slippage_baseline_bps=3.0,
            max_forecast_age_seconds=86_400.0,
        ),
        max_dispersion=0.10,
    )

    pipeline = Pipeline(
        data=data,
        forecaster=StubForecaster(provider),
        desk=desk,
        governor=TokenGovernor(
            pricing=ModelPricing(input_per_mtok=Decimal(3), output_per_mtok=Decimal(15)),
            hard_cap_usd_per_day=Decimal("1000"),
            per_debate_ceiling_usd=Decimal("0.30"),
            typical_debate_cost_usd=Decimal("0.05"),
        ),
        council=FakeCouncil(),
        config=PipelineConfig(
            max_dispersion=0.10,
            ranking=RankingPolicy(min_edge_score=args.min_edge, max_debates_per_cycle=5),
        ),
    )

    report = await run_backtest(
        pipeline,
        provider,
        broker,
        config=BacktestConfig(
            warmup_bars=args.warmup,
            step_bars=args.step,
            starting_balance=args.balance,
        ),
        tape_length=len(bars),
    )

    print(report.render())  # noqa: T201
    print(  # noqa: T201
        f"  tape: {args.bars} bars, seed {args.seed}, drift {args.drift}"
        f"{'  (NO EDGE BY CONSTRUCTION)' if args.drift == 0 else ''}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
