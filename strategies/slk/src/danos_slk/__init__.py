"""SLK: Structure, Liquidity, Key level.

Mechanical detectors codified from the strategy source in docs/Trading strats.md.

    "Find liquidity sitting close to a key level, subject it to structure, and
     trade the delivery from one key level to the next."

WHAT THIS PACKAGE IS: the detectors. Levels, sweeps, breaks, structural points,
inducement. Pure functions over bar series, no I/O, no state.

WHAT IT IS DELIBERATELY NOT: a source of truth about whether any of this works.
The source makes eight separate probability claims (70-80% win rates, ~90% wick
rotation, ~70% open-close return) and NOT ONE has a sample, a period, a pair list
or a trade log behind it. Every example in it is a winner narrated after the fact.

Those claims are hypotheses. This package exists so the replay harness can turn
them into measurements. Until then nothing here is evidence of an edge, and the
L3 mandate governs size regardless of what these detectors say.
"""

from __future__ import annotations

from danos_slk.bars import Bar, Series
from danos_slk.inducement import Inducement, find_inducement, mark_swept, target_selection
from danos_slk.levels import (
    KeyLevel,
    LevelKind,
    Polarity,
    apply_flips,
    broke_as_body,
    find_all_levels,
    find_open_close_levels,
    find_swing_levels,
)
from danos_slk.structure import (
    Direction,
    LiquidityKind,
    Range,
    StructuralPoint,
    SweepOrBreak,
    classify_sweep_or_break,
    count_broken_structural_points,
    find_structural_points,
    scan_sweeps_and_breaks,
    trend_state,
)

__version__ = "0.1.0"

__all__ = [
    "Bar",
    "Direction",
    "Inducement",
    "KeyLevel",
    "LevelKind",
    "LiquidityKind",
    "Polarity",
    "Range",
    "Series",
    "StructuralPoint",
    "SweepOrBreak",
    "apply_flips",
    "broke_as_body",
    "classify_sweep_or_break",
    "count_broken_structural_points",
    "find_all_levels",
    "find_inducement",
    "find_open_close_levels",
    "find_structural_points",
    "find_swing_levels",
    "mark_swept",
    "scan_sweeps_and_breaks",
    "target_selection",
    "trend_state",
]
