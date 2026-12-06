from __future__ import annotations

from analysis.studies.d1_rebuild.methods_expansion_churn import jaccard, tab_statistics


def test_missing_calendar_day_is_not_replaced_by_next_observation():
    members = [f"wallet{i}" for i in range(50)]
    snapshots = {
        "2026-05-07": {"tabs": {"OVERALL/ALL": members}},
        "2026-05-09": {"tabs": {"OVERALL/ALL": members}},
    }
    result = tab_statistics(snapshots, "OVERALL/ALL")["10"]
    assert result["lags"]["1"]["calendar_pairs_available"] == 0
    assert result["lags"]["1"]["calendar_pairs_unavailable"] == 2
    assert result["lags"]["1"]["calendar_pairs_total"] == 2
    assert result["median_consecutive_observed_days"] == 1


def test_overlap_uses_union_not_denominator_of_one_list():
    assert jaccard({1, 2}, {2, 3}) == 1 / 3
    assert jaccard(set(), set()) is None


def test_ambiguous_top50_does_not_invalidate_known_top10():
    members = [f"wallet{i}" for i in range(50)]
    snapshots = {"2026-05-07": {
        "tabs": {"OVERALL/ALL": members},
        "unavailable_prefixes": {"OVERALL/ALL": {"50": ["conflicting_wallets_at_same_rank"]}},
    }}
    result = tab_statistics(snapshots, "OVERALL/ALL")
    assert result["10"]["snapshot_count"] == 1
    assert result["50"]["snapshot_count"] == 0
    assert result["50"]["unclassified_snapshot_dates"] == ["2026-05-07"]
