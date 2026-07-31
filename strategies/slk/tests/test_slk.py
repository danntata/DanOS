"""SLK detector tests.

Every test is built from a hand-constructed bar series where the correct answer
is obvious by inspection, so a failure means the detector is wrong rather than
the fixture being ambiguous.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from danos_slk import (
    Bar,
    Direction,
    LevelKind,
    Polarity,
    Series,
    apply_flips,
    broke_as_body,
    classify_sweep_or_break,
    count_broken_structural_points,
    find_inducement,
    find_open_close_levels,
    find_structural_points,
    find_swing_levels,
    mark_swept,
    target_selection,
    trend_state,
)

T0 = datetime(2026, 7, 1, tzinfo=UTC)


def bar(i: int, o: str, h: str, low: str, c: str) -> Bar:
    return Bar(ts=T0 + timedelta(hours=i), open=D(o), high=D(h), low=D(low), close=D(c))


class TestBar:
    def test_body_view_ignores_wicks(self) -> None:
        b = bar(0, "100", "120", "80", "110")
        assert b.body_high == D("110")
        assert b.body_low == D("100")
        assert b.range_size == D("40")
        assert b.body_size == D("10")

    def test_bodies_overlap(self) -> None:
        a = bar(0, "100", "115", "95", "110")
        b = bar(1, "108", "118", "100", "112")
        assert a.overlaps_body(b)

    def test_bodies_do_not_overlap(self) -> None:
        a = bar(0, "100", "112", "95", "110")
        b = bar(1, "115", "125", "113", "120")
        assert not a.overlaps_body(b)

    def test_engulfing_requires_a_bigger_body(self) -> None:
        small = bar(0, "100", "106", "99", "105")
        big = bar(1, "99", "112", "98", "111")
        assert big.engulfs(small)
        assert not small.engulfs(big)


class TestSwingLevels:
    def test_a_shape_is_a_peak_of_CLOSES_not_highs(self) -> None:
        """The whole point of the line-chart rule: a bar with the highest HIGH
        is not an A-shape unless it also has the highest CLOSE."""
        series = Series(
            [
                bar(0, "100", "101", "99", "100"),
                bar(1, "100", "130", "99", "105"),  # tallest WICK, modest close
                bar(2, "105", "112", "104", "110"),  # highest CLOSE -> the real A-shape
                bar(3, "110", "111", "100", "102"),
            ]
        )
        levels = find_swing_levels(series)
        a_shapes = [level for level in levels if level.kind is LevelKind.A_SHAPE]
        assert len(a_shapes) == 1
        assert a_shapes[0].price == D("110")  # not 130
        assert a_shapes[0].polarity is Polarity.SELL

    def test_v_shape_is_a_trough_of_closes(self) -> None:
        series = Series(
            [
                bar(0, "110", "111", "108", "109"),
                bar(1, "109", "110", "100", "102"),
                bar(2, "102", "108", "101", "107"),
            ]
        )
        v = [level for level in find_swing_levels(series) if level.kind is LevelKind.V_SHAPE]
        assert len(v) == 1
        assert v[0].price == D("102")
        assert v[0].polarity is Polarity.BUY

    def test_width_filters_noise(self) -> None:
        series = Series([bar(i, "100", "101", "99", str(100 + (i % 2))) for i in range(9)])
        assert len(find_swing_levels(series, width=1)) > 0
        assert find_swing_levels(series, width=3) == []

    def test_endpoints_are_never_levels(self) -> None:
        # A swing needs bars on BOTH sides; the last bar cannot be confirmed yet.
        series = Series([bar(0, "100", "101", "99", "100"), bar(1, "100", "111", "99", "110")])
        assert find_swing_levels(series) == []

    def test_width_must_be_positive(self) -> None:
        series = Series([bar(i, "100", "101", "99", "100") for i in range(3)])
        with pytest.raises(ValueError, match="width"):
            find_swing_levels(series, width=0)


class TestOpenClose:
    def test_detects_overlapping_consecutive_bodies(self) -> None:
        series = Series(
            [
                bar(0, "100", "112", "99", "110"),
                bar(1, "108", "115", "107", "113"),
            ]
        )
        levels = find_open_close_levels(series)
        assert len(levels) == 1
        level = levels[0]
        assert level.kind is LevelKind.OPEN_CLOSE
        assert level.polarity is Polarity.EITHER
        assert level.is_band
        assert level.band_low == D("108")
        assert level.band_high == D("110")

    def test_non_consecutive_overlap_is_not_an_open_close(self) -> None:
        series = Series(
            [
                bar(0, "100", "112", "99", "110"),
                bar(1, "130", "140", "129", "135"),
                bar(2, "108", "115", "107", "112"),
            ]
        )
        assert find_open_close_levels(series) == []

    def test_band_contains_price(self) -> None:
        series = Series(
            [
                bar(0, "100", "112", "99", "110"),
                bar(1, "108", "115", "107", "113"),
            ]
        )
        level = find_open_close_levels(series)[0]
        assert level.contains(D("109"))
        assert not level.contains(D("120"))


class TestPolarityFlip:
    def test_wick_through_is_NOT_a_break(self) -> None:
        """The distinction between an entry and a stop-out."""
        series = Series(
            [
                bar(0, "100", "101", "99", "100"),
                bar(1, "100", "112", "99", "110"),
                bar(2, "110", "111", "100", "102"),
            ]
        )
        a_shape = [x for x in find_swing_levels(series) if x.kind is LevelKind.A_SHAPE][0]
        wick_only = bar(9, "105", "130", "104", "108")  # spikes above 110, closes below
        assert not broke_as_body(wick_only, a_shape)

    def test_body_close_through_IS_a_break(self) -> None:
        series = Series(
            [
                bar(0, "100", "101", "99", "100"),
                bar(1, "100", "112", "99", "110"),
                bar(2, "110", "111", "100", "102"),
            ]
        )
        a_shape = [x for x in find_swing_levels(series) if x.kind is LevelKind.A_SHAPE][0]
        body_through = bar(9, "105", "125", "104", "120")
        assert broke_as_body(body_through, a_shape)

    def test_a_shape_flips_to_buy(self) -> None:
        series = Series(
            [
                bar(0, "100", "101", "99", "100"),
                bar(1, "100", "112", "99", "110"),
                bar(2, "110", "111", "100", "102"),
                bar(3, "102", "125", "101", "120"),  # closes above the A-shape
            ]
        )
        levels = apply_flips(series, find_swing_levels(series))
        a = [x for x in levels if x.kind is LevelKind.A_SHAPE][0]
        assert a.flipped
        assert a.polarity is Polarity.BUY
        assert a.disrespect_count == 1

    def test_v_shape_flips_to_sell(self) -> None:
        series = Series(
            [
                bar(0, "110", "111", "108", "109"),
                bar(1, "109", "110", "100", "102"),
                bar(2, "102", "108", "101", "107"),
                bar(3, "107", "108", "90", "95"),  # closes below the V-shape
            ]
        )
        levels = apply_flips(series, find_swing_levels(series))
        v = [x for x in levels if x.kind is LevelKind.V_SHAPE][0]
        assert v.flipped
        assert v.polarity is Polarity.SELL

    def test_a_level_cannot_be_broken_by_an_earlier_bar(self) -> None:
        series = Series(
            [
                bar(0, "100", "200", "99", "190"),  # huge bar BEFORE the level exists
                bar(1, "100", "101", "99", "100"),
                bar(2, "100", "112", "99", "110"),
                bar(3, "110", "111", "100", "102"),
            ]
        )
        levels = apply_flips(series, find_swing_levels(series))
        assert all(not x.flipped for x in levels if x.kind is LevelKind.A_SHAPE)

    def test_validity_counts_the_three_source_factors(self) -> None:
        from danos_slk.levels import KeyLevel

        base = KeyLevel(
            kind=LevelKind.A_SHAPE, price=D("110"), ts=T0, index=1, polarity=Polarity.SELL
        )
        assert base.validity == 0
        loaded = KeyLevel(
            kind=LevelKind.A_SHAPE,
            price=D("110"),
            ts=T0,
            index=1,
            polarity=Polarity.SELL,
            sponsored_a_move=True,
            disrespect_count=2,
            overlaps_imbalance=True,
        )
        assert loaded.validity == 3


class TestSweepVsBreak:
    def test_sweep_leaves_the_extreme_intact(self) -> None:
        b = bar(0, "100", "115", "99", "105")  # wick above 110, close below
        result = classify_sweep_or_break(b, D("110"), Direction.BULLISH)
        assert result is not None
        assert result.is_sweep
        assert not result.relocates_extreme

    def test_break_relocates_the_extreme(self) -> None:
        b = bar(0, "100", "115", "99", "112")
        result = classify_sweep_or_break(b, D("110"), Direction.BULLISH)
        assert result is not None
        assert result.is_break
        assert result.relocates_extreme

    def test_untouched_level_returns_none(self) -> None:
        b = bar(0, "100", "105", "99", "103")
        assert classify_sweep_or_break(b, D("110"), Direction.BULLISH) is None

    def test_bearish_side(self) -> None:
        swept = bar(0, "100", "101", "85", "95")
        broke = bar(1, "100", "101", "85", "88")
        assert classify_sweep_or_break(swept, D("90"), Direction.BEARISH).is_sweep  # type: ignore[union-attr]
        assert classify_sweep_or_break(broke, D("90"), Direction.BEARISH).is_break  # type: ignore[union-attr]


class TestStructuralPoints:
    """A swing low needs HIGHER lows on both sides. An ascending sequence of bar
    lows contains no swing lows at all - which is what made an earlier version of
    these tests pass vacuously against an empty list.
    """

    @staticmethod
    def _bull_leg() -> Series:
        #                          low      swing?
        return Series(
            [
                bar(0, "115", "118", "110", "116"),  # 110
                bar(1, "116", "117", "100", "112"),  # 100   <- swing low (110 > 100 < 105)
                bar(2, "112", "120", "105", "118"),  # 105
                bar(3, "118", "122", "103", "120"),  # 103   <- swing low (105 > 103 < 112)
                bar(4, "120", "130", "112", "128"),  # 112
            ]
        )

    def test_finds_the_swing_lows(self) -> None:
        points = find_structural_points(self._bull_leg(), Direction.BULLISH)
        assert len(points) == 2, "fixture must actually contain swing lows"
        assert [p.price for p in points] == [D("100"), D("103")]

    def test_bull_leg_keeps_only_higher_lows(self) -> None:
        points = find_structural_points(self._bull_leg(), Direction.BULLISH)
        prices = [p.price for p in points]
        assert len(prices) >= 2
        assert prices == sorted(prices), "structural points in a bull leg must ascend"

    def test_no_breaks_means_intact(self) -> None:
        points = count_broken_structural_points(
            self._bull_leg(), find_structural_points(self._bull_leg(), Direction.BULLISH)
        )
        assert len(points) == 2
        assert trend_state(points) == "intact"

    def test_one_broken_point_confirms_a_weak_extreme(self) -> None:
        bars = [*self._bull_leg(), bar(5, "128", "129", "101", "102")]
        series = Series(bars)  # closes 102: below the 103 point, above the 100 one
        points = count_broken_structural_points(
            series, find_structural_points(series, Direction.BULLISH)
        )
        assert sum(1 for p in points if p.broken) == 1
        assert trend_state(points) == "weak_extreme_confirmed"

    def test_both_points_broken_flips_the_trend(self) -> None:
        bars = [*self._bull_leg(), bar(5, "128", "129", "95", "97")]
        series = Series(bars)  # closes 97: below BOTH structural points
        points = count_broken_structural_points(
            series, find_structural_points(series, Direction.BULLISH)
        )
        assert sum(1 for p in points if p.broken) == 2
        assert trend_state(points) == "trend_flip"

    def test_a_wick_below_a_structural_point_does_not_break_it(self) -> None:
        # Same distinction as levels: body close only.
        bars = [*self._bull_leg(), bar(5, "128", "129", "95", "125")]
        series = Series(bars)
        points = count_broken_structural_points(
            series, find_structural_points(series, Direction.BULLISH)
        )
        assert trend_state(points) == "intact"

    def test_two_broken_points_flip_the_trend(self) -> None:
        from danos_slk.structure import StructuralPoint

        pts = [
            StructuralPoint(
                index=1, ts=T0, price=D("104"), direction=Direction.BULLISH, broken=True
            ),
            StructuralPoint(
                index=3, ts=T0, price=D("112"), direction=Direction.BULLISH, broken=True
            ),
        ]
        assert trend_state(pts) == "trend_flip"


class TestInducement:
    def _buy_level(self):
        from danos_slk.levels import KeyLevel

        return KeyLevel(
            kind=LevelKind.V_SHAPE, price=D("100"), ts=T0, index=0, polarity=Polarity.BUY
        )

    def test_signature_construction(self) -> None:
        """Next candle trades CLOSE to the level without tapping it."""
        series = Series(
            [
                bar(0, "110", "112", "108", "109"),
                bar(1, "109", "110", "100.5", "105"),  # low 100.5, level 100 -> no tap
            ]
        )
        ind = find_inducement(series, self._buy_level(), proximity=D("1"))
        assert ind is not None
        assert ind.price == D("110")  # the pool is that candle's HIGH
        assert ind.distance == D("0.5")

    def test_a_tap_means_there_is_no_inducement(self) -> None:
        series = Series(
            [
                bar(0, "110", "112", "108", "109"),
                bar(1, "109", "110", "99", "105"),  # went through the level
            ]
        )
        assert find_inducement(series, self._buy_level(), proximity=D("1")) is None

    def test_too_far_away_is_not_an_inducement(self) -> None:
        series = Series(
            [
                bar(0, "110", "112", "108", "109"),
                bar(1, "109", "110", "108", "109"),  # 8 away, proximity 1
            ]
        )
        assert find_inducement(series, self._buy_level(), proximity=D("1")) is None

    def test_unswept_inducement_is_not_valid(self) -> None:
        series = Series(
            [
                bar(0, "110", "112", "108", "109"),
                bar(1, "109", "110", "100.5", "105"),
            ]
        )
        ind = find_inducement(series, self._buy_level(), proximity=D("1"))
        assert ind is not None
        assert not ind.is_valid

    def test_sweeping_the_pool_validates_it(self) -> None:
        series = Series(
            [
                bar(0, "110", "112", "108", "109"),
                bar(1, "109", "110", "100.5", "105"),
                bar(2, "105", "111", "104", "106"),  # takes out the 110 pool
            ]
        )
        ind = find_inducement(series, self._buy_level(), proximity=D("1"))
        assert ind is not None
        swept = mark_swept(series, ind, Direction.BULLISH)
        assert swept.is_valid
        assert swept.swept_index == 2

    def test_proximity_must_be_positive(self) -> None:
        series = Series([bar(0, "110", "112", "108", "109")])
        with pytest.raises(ValueError, match="proximity"):
            find_inducement(series, self._buy_level(), proximity=D("0"))


class TestTargetSelection:
    def test_inducement_present_uses_the_broken_level(self) -> None:
        from danos_slk.inducement import Inducement
        from danos_slk.levels import KeyLevel

        level = KeyLevel(
            kind=LevelKind.V_SHAPE, price=D("100"), ts=T0, index=0, polarity=Polarity.BUY
        )
        ind = Inducement(
            index=1, ts=T0, price=D("110"), level_price=D("100"), distance=D("0.5"), swept=True
        )
        assert target_selection(level, ind) == "broken_level"

    def test_inducement_absent_goes_to_the_extreme(self) -> None:
        from danos_slk.levels import KeyLevel

        level = KeyLevel(
            kind=LevelKind.V_SHAPE, price=D("100"), ts=T0, index=0, polarity=Polarity.BUY
        )
        assert target_selection(level, None) == "extreme"

    def test_unswept_inducement_still_goes_to_the_extreme(self) -> None:
        from danos_slk.inducement import Inducement
        from danos_slk.levels import KeyLevel

        level = KeyLevel(
            kind=LevelKind.V_SHAPE, price=D("100"), ts=T0, index=0, polarity=Polarity.BUY
        )
        ind = Inducement(
            index=1, ts=T0, price=D("110"), level_price=D("100"), distance=D("0.5"), swept=False
        )
        assert target_selection(level, ind) == "extreme"


class TestSeries:
    def test_orders_by_timestamp(self) -> None:
        s = Series([bar(2, "1", "1", "1", "1"), bar(0, "1", "1", "1", "1")])
        assert s[0].ts < s[1].ts

    def test_rejects_duplicate_timestamps(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            Series([bar(0, "1", "1", "1", "1"), bar(0, "2", "2", "2", "2")])
