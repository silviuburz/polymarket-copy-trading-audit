from datetime import datetime, timezone

from analysis.studies.d1_rebuild.frl_r1_book_extract import hour_targets, hours_for_follow, load_sums


def ts(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def test_window_covers_lookback_before_entry_and_margin_after_observation():
    # entry 12:10 -> lookback starts 11:40; observation 12:40 -> margin ends 12:55
    assert hours_for_follow(ts("2026-06-01T12:10:00"), ts("2026-06-01T12:40:00")) == [
        "2026-06-01T11", "2026-06-01T12"]
    # observation 12:50 -> margin ends 13:05, so hour 13 is needed too
    assert hours_for_follow(ts("2026-06-01T12:40:00"), ts("2026-06-01T12:50:00")) == [
        "2026-06-01T12", "2026-06-01T13"]


def test_window_lookback_can_be_widened_for_amendment_a7():
    # entry 12:10 with a 6-hour lookback starts at 06:10
    assert hours_for_follow(ts("2026-06-01T12:10:00"), ts("2026-06-01T12:40:00"), lookback_s=6 * 3600) == [
        f"2026-06-01T{h:02d}" for h in range(6, 13)]


def test_hour_targets_lowercase_and_union_markets_per_hour():
    follows = [
        {"entry_ts": ts("2026-06-01T12:40:00"), "observation_ts": ts("2026-06-01T12:50:00"), "conditionId": "0xABC"},
        {"entry_ts": ts("2026-06-01T13:20:00"), "observation_ts": ts("2026-06-01T13:30:00"), "conditionId": "0xdef"},
    ]
    targets = hour_targets(follows)
    assert targets["2026-06-01T12"] == {"0xabc", "0xdef"}
    assert targets["2026-06-01T13"] == {"0xabc", "0xdef"}


def test_load_sums_keeps_file_names_and_lowercase_digests(tmp_path):
    path = tmp_path / "SHA256SUMS.txt"
    path.write_text("AA11  pmxt/v2/polymarket_orderbook_2026-05-23T12.parquet\n"
                    "bb22 *polymarket_orderbook_2026-05-23T13.parquet\n", encoding="utf-8")
    assert load_sums(path) == {"polymarket_orderbook_2026-05-23T12.parquet": "aa11",
                               "polymarket_orderbook_2026-05-23T13.parquet": "bb22"}
