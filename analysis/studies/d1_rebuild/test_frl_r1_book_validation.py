from datetime import datetime

from analysis.studies.d1_rebuild.frl_r1_book_validation import (
    DEGRADED_DAYS, RANGES, compare, draw_hours, file_name, gap_band, hours_between, previous_hour, print_within)


def test_print_within_flags_trade_prints_up_to_one_second_before_the_snapshot():
    assert print_within([9_000, 10_000], 10_000) and print_within([9_000], 10_000)
    assert not print_within([8_999, 10_001], 10_000) and not print_within([], 10_000)


def test_gap_bands_extend_to_six_hours():
    assert [gap_band(m * 60_000) for m in (5, 20, 45, 90, 200)] == [
        "<=5 min", "15-30 min", "30-60 min", "60-120 min", "120-360 min"]


def test_draw_hours_is_seeded_and_skips_degraded_days():
    sums = {file_name(h): "x" for first, last in RANGES for h in hours_between(previous_hour(first), last)}
    hours = draw_hours(sums, seed=20261202)
    assert hours == draw_hours(sums, seed=20261202) and len(hours) == 6
    assert sum(h < "2026-06" for h in hours) == 3
    assert not any(datetime.strptime(h, "%Y-%m-%dT%H").date() in DEGRADED_DAYS for h in hours)


def test_draw_hours_needs_the_previous_hour_in_the_checksum_list():
    sums = {file_name(h): "x" for first, last in RANGES for h in hours_between(first, last)}
    assert all(previous_hour(h) >= first for h in draw_hours(sums) for first, _ in RANGES if h[:7] == first[:7])


def test_compare_scores_best_ask_average_price_and_fill_outcome():
    assert compare({0.5: 1000.0}, {0.5: 1000.0}) == {
        "best_ask_equal": True, "vwap_within_half_cent": True, "fill_outcome_equal": True}
    assert compare({0.5: 1000.0}, {0.6: 1000.0}) == {
        "best_ask_equal": False, "vwap_within_half_cent": False, "fill_outcome_equal": True}
    assert compare({}, {}) == {"best_ask_equal": True, "vwap_within_half_cent": None, "fill_outcome_equal": True}
