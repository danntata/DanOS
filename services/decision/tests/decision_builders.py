"""Shared builders for the decision tests.

`make_governor` exists because the constructor enforces cap >= ceiling >=
typical, and a test that lowers only the cap gets an incoherent config and a
constructor error that looks like a bug in the code under test. Two separate
test modules hit that trap independently, which is the argument for one factory
rather than a copy in each file.
"""

from __future__ import annotations

from decimal import Decimal

from danos_contracts.events import KronosForecast
from danos_decision import ModelPricing, TokenGovernor

# Roughly frontier-tier pricing. Supplied explicitly, never a module default -
# vendors differ by an order of magnitude and a wrong default silently
# mis-estimates every grant.
FRONTIER = ModelPricing(input_per_mtok=Decimal(3), output_per_mtok=Decimal(15))
CHEAP = ModelPricing(input_per_mtok=Decimal("0.27"), output_per_mtok=Decimal("1.10"))

# One 8k-in/2k-out debate at FRONTIER costs 0.054, so "typical" sits just under
# the price of a real debate.
DEFAULT_CEILING = Decimal("0.30")
DEFAULT_TYPICAL = Decimal("0.05")


def make_governor(**over: object) -> TokenGovernor:
    """A coherent governor by default; any field can still be overridden.

    Lowering `hard_cap_usd_per_day` alone pulls the ceiling and typical cost
    down with it, so budget-pressure tests read as "a small budget" rather than
    failing on validation.
    """
    base: dict[str, object] = {
        "pricing": FRONTIER,
        "hard_cap_usd_per_day": Decimal("1.00"),
    }
    base.update(over)

    cap = base["hard_cap_usd_per_day"]
    assert isinstance(cap, Decimal)
    if "per_debate_ceiling_usd" not in base:
        base["per_debate_ceiling_usd"] = min(DEFAULT_CEILING, cap)

    ceiling = base["per_debate_ceiling_usd"]
    assert isinstance(ceiling, Decimal)
    if "typical_debate_cost_usd" not in base:
        base["typical_debate_cost_usd"] = min(DEFAULT_TYPICAL, ceiling)

    return TokenGovernor(**base)  # type: ignore[arg-type]


def make_forecast(
    *,
    symbol: str = "XAUUSD",
    prob_up: float = 0.80,
    move: float = 1.0,
    disp: float = 0.02,
) -> KronosForecast:
    return KronosForecast(
        snapshot_id=f"snap-{symbol}",
        symbol=symbol,
        model="kronos-mini",
        horizon_bars=12,
        sample_count=30,
        p10=Decimal(3340),
        p50=Decimal(3355),
        p90=Decimal(3370),
        low_p05=Decimal(3335),
        high_p95=Decimal(3375),
        direction_prob_up=prob_up,
        expected_move_pct=move,
        dispersion=disp,
        edge_score=abs(move) * (abs(prob_up - 0.5) * 2) / (1 + disp),
        latency_ms=300,
    )
