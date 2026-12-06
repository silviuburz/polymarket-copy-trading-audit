from __future__ import annotations

import gzip
import json
import math

import pytest

from analysis.studies.d1_rebuild.leader_price_floor_audit import (
    RULES, SUMMARY_FILES, accepted_records, apply_floor, audit_case, audit_follow_order, audit_rows,
    build_cases_floor_report, check_parity, floor_fill, floored_contrast_rows,
    summarize_a1_clock_floor, summarize_a2_accepted_floor, summary_entries,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_writer

PRIMARY, CONSERVATIVE = RULES


def follow(unit, mid, leader, payout, hours, action_ts=1_000):
    observation = action_ts + 3600
    return {"unit": unit, "mid": mid, "leader_price": leader, "payout": payout,
            "action_ts": action_ts, "observation_ts": observation,
            "resolution_ts": observation + int(hours * 3600),
            "return_pct": 100 * (payout / (mid + .01) - 1)}


def test_primary_floor_charges_at_least_the_leader_fill():
    assert floor_fill(.90, .999, PRIMARY) == pytest.approx(.999)
    assert floor_fill(.95, .90, PRIMARY) == pytest.approx(.96)
    assert floor_fill(.50, .60, PRIMARY) == pytest.approx(.60)


def test_conservative_floor_adds_the_premium_and_drops_fills_above_one():
    assert floor_fill(.50, .60, CONSERVATIVE) == pytest.approx(.61)
    priced, exits = apply_floor([follow("a", .90, .999, 1.0, .5)], CONSERVATIVE, .01)
    assert priced == [] and exits["fill_above_one_after_floor"] == 1


@pytest.mark.parametrize("leader", [None, 1.2, -0.1, math.nan, True])
def test_unusable_leader_price_is_counted_not_imputed(leader):
    assert floor_fill(.5, leader, PRIMARY) is None
    priced, exits = apply_floor([follow("a", .5, leader, 1.0, 2)], PRIMARY, .01)
    assert priced == [] and exits == {"unusable_leader_price": 1}


def test_floor_never_raises_a_return_above_the_baseline():
    for mid in (0.0, .2, .5, .9, .98):
        for leader in (0.0, .1, .5, .91, .99, 1.0):
            for payout in (0.0, 1.0):
                row = follow("a", mid, leader, payout, 3)
                for rule in RULES:
                    for priced in apply_floor([row], rule, .01)[0]:
                        assert priced["return_pct"] <= row["return_pct"] + 1e-9


def test_audit_rows_accounts_for_every_follow_and_holding_bucket():
    rows = [follow("a", .90, .999, 1.0, .5), follow("a", .40, .30, 1.0, 3),
            follow("b", .60, .70, 0.0, 30), follow("b", .20, None, 1.0, 10)]
    result = audit_rows(rows)
    assert result["baseline"]["n"] == 4
    assert sum(bucket["n"] for bucket in result["by_holding_time"]) == 4
    for rule in RULES:
        assert sum(result["floors"][rule]["first_exit"].values()) == 4
    assert result["floors"][PRIMARY]["first_exit"] == {"priced": 3, "unusable_leader_price": 1}
    assert result["floors"][CONSERVATIVE]["first_exit"]["fill_above_one_after_floor"] == 1
    assert result["price_gap"]["pct_observed_below_leader_price"] == pytest.approx(200 / 3)
    assert result["leader_own_return_same_events"]["n"] == 3


def test_parity_failure_stops_the_audit():
    summary = {"n": 10, "mean_pct": 1.0}
    assert check_parity("arm", summary, 10, 1.0)["passed"]
    with pytest.raises(ValueError, match="does not reproduce"):
        check_parity("arm", summary, 11, 1.0)
    with pytest.raises(ValueError, match="does not reproduce"):
        check_parity("arm", summary, 10, 1.01)


def case(case_id, start, end, n, mean):
    return {"case_id": case_id, "evidence_file": f"{case_id}.json.gz", "evidence_sha256": "x",
            "arm": "historical", "start": start, "end": end, "selection": {}, "execution": {},
            "full_support": {"n": n, "mean_pct": mean}}


def write_summaries(directory, documents):
    for name, document in zip(SUMMARY_FILES, documents):
        (directory / name).write_text(json.dumps(document), encoding="utf-8")


def test_summary_entries_merge_repeated_cases_and_resolve_views(tmp_path):
    base = case("a", 0, 100, 2, 5.0)
    window = {"label": "w1", "start": 0, "end": 50, "cap_mode": "carried", "parent_case_id": "a",
              "parent_evidence_sha256": "x", "full_support": {"n": 1, "mean_pct": 9.0}}
    order = {"selection": {}, "parent_case_id": "b", "parent_evidence_sha256": "x", "buckets": {}}
    write_summaries(tmp_path, [
        {"arms": {"historical": {"baseline": base, "windows": [window]}}},
        {"arms": {"historical": {"rows": [base, case("b", 0, 100, 3, -1.0)]}}},
        {"arms": {"historical": {"marginal_follow_order": [order]}}}, {"arms": {}},
    ])
    replay = {"arms": {"historical": [{**window, "parent_case_id": "replay", "parent_evidence_sha256": "y"}]}}
    checkpoints = tmp_path / "checkpoints.json"
    checkpoints.write_text(json.dumps(replay), encoding="utf-8")
    entries, orders = summary_entries(tmp_path, checkpoints)
    assert {entry["case"]["case_id"]: entry["locations"] for entry in entries} == {
        "a": ["d1_extended_oos_120d_150d_summary.arms.historical.baseline",
              "d2_leader_identification_funnel.arms.historical.rows[0]"],
        "b": ["d2_leader_identification_funnel.arms.historical.rows[1]"],
        "a:w1": ["d1_extended_oos_120d_150d_summary.arms.historical.windows[0]",
                 "checkpoints.arms.historical[0]"],
    }
    assert [order["parent"]["case_id"] for order in orders] == ["b"]
    write_summaries(tmp_path, [{"a": case("a", 0, 100, 2, 5.0)}, {"a": case("a", 0, 100, 2, 6.0)},
                               {}, {}])
    with pytest.raises(ValueError, match="differs"):
        summary_entries(tmp_path)


def test_accepted_records_reads_streamed_and_legacy_evidence(tmp_path):
    rows = [{"first_exit": "accepted", "id": 1}, {"first_exit": "cap_suppressed", "id": 2},
            {"first_exit": "accepted", "id": 3}]
    streamed = tmp_path / "streamed.json.gz"
    with candidate_writer(streamed, {"case": {}}) as append:
        for row in rows:
            append(row)
    legacy = tmp_path / "legacy.json.gz"
    with gzip.open(legacy, "wt", encoding="utf-8") as handle:
        json.dump({"case": {}, "candidate_records": rows}, handle, indent=1)
    for path in (streamed, legacy):
        assert [row["id"] for row in accepted_records(path)] == [1, 3]


def test_audit_case_restricts_to_the_window_and_flags_parity_without_raising():
    rows = [follow("a", .90, .999, 1.0, .5, action_ts=10), follow("a", .40, .30, 0.0, 3, action_ts=90)]
    window = {"case": case("w", 0, 50, 1, rows[0]["return_pct"]), "locations": ["d1"]}
    result = audit_case(window, rows)
    assert result["parity"]["passed"] and result["baseline"]["n"] == 1
    assert result["floors"][PRIMARY]["summary"]["mean_pct"] == pytest.approx(100 * (1 / .999 - 1))
    wrong = {"case": case("w", 0, 100, 1, 0.0), "locations": ["d1"]}
    assert not audit_case(wrong, rows)["parity"]["passed"]


def test_follow_order_buckets_reproduce_by_index_and_flag_mismatches():
    rows = [{**follow("a", .90, .999, 1.0, .5), "spell_follow_index": 1, "lifetime_follow_index": 1},
            {**follow("a", .40, .30, 0.0, 3), "spell_follow_index": 2, "lifetime_follow_index": 4}]

    def bucket(low, high, n, mean):
        return {"first_index": low, "last_index": high, "full_support": {"n": n, "mean_pct": mean}}

    node = {"buckets": {"spell": [bucket(1, 1, 1, rows[0]["return_pct"]), bucket(2, None, 1, -100.0)],
                        "lifetime": [bucket(2, 3, 1, 0.0)]}}
    parent = {"case_id": "p", "arm": "historical", "selection": {}}
    result = audit_follow_order({"parent": parent, "node": node, "location": "d3"}, rows)
    assert [(b["axis"], b["first_index"], b["parity"]["passed"]) for b in result["buckets"]] == [
        ("spell", 1, True), ("spell", 2, True), ("lifetime", 2, False)]
    assert result["buckets"][0]["floors"][PRIMARY]["mean_pct"] == pytest.approx(100 * (1 / .999 - 1))


def test_contrast_rows_are_repriced_but_keep_the_observed_price_for_strata():
    rows = [{"follower_mid_price": .90, "leader_price": .99, "outcome": 1.0, "modeled_return_pct": 9.89},
            {"follower_mid_price": .40, "leader_price": None, "outcome": 0.0, "modeled_return_pct": -100.0}]
    priced = floored_contrast_rows(rows, PRIMARY, .01)
    assert len(priced) == 1 and priced[0]["follower_mid_price"] == .90
    assert priced[0]["modeled_return_pct"] == pytest.approx(100 * (1 / .99 - 1))


def test_a1_and_a2_clock_floor_summaries_reprice_accepted_follows():
    candidate = {
        "sequence": 1, "leader_unit": 1, "conditionId": "c", "outcome_side": "Yes",
        "side": "BUY", "raw_index": 0, "score_resolution_ts": 9, "ranking_ts": 10,
        "trade_ts": 11, "entry_ts": 3611, "reference_resolution_ts": 5000,
        "wallet_close_ts": 5000, "reference_payouts": [1.0, 0.0], "store_outcome": 1.0,
        "store_status": 3, "reference_join": "verified", "leader_price": 0.99,
        "quote": {"status": "available", "timestamp": 4000, "price": 0.89, "source": "history"},
    }
    a1 = summarize_a1_clock_floor({"candidates": [candidate]})
    assert a1["modes"]["baseline"]["conditional"]["common"]["direct_mean_pct"] == pytest.approx(11.1111)
    assert a1["modes"][PRIMARY]["conditional"]["common"]["direct_mean_pct"] == pytest.approx(100 * (1 / .99 - 1))
    assert a1["modes"][CONSERVATIVE]["conditional"]["common"]["direct_mean_pct"] == pytest.approx(0.0)

    accepted = {"end_to_end_wallet_clock_policy": [{
        "event_id": 7, "unit": 1, "source": "history", "mid": 0.89, "payout": 1.0,
        "action_ts": 11, "observation_ts": 4000, "resolution_ts": 5000, "return_pct": 11.1111,
    }]}
    a2 = summarize_a2_accepted_floor(accepted, {7: 0.99})
    assert a2["policies"]["end_to_end_wallet_clock_policy"][PRIMARY]["direct_mean_pct"] == pytest.approx(
        100 * (1 / .99 - 1))


def test_cases_report_uses_deterministic_case_id_independent_sort_order():
    rows = [follow("a", .90, .99, 1.0, .5, action_ts=10)]
    first = audit_case({"case": {**case("z-id", 0, 100, 1, rows[0]["return_pct"]),
                                 "selection": {"metric": "brier"}, "execution": {"delay": 3600}},
                        "locations": ["d1"]}, rows)
    second = audit_case({"case": {**case("a-id", 0, 100, 1, rows[0]["return_pct"]),
                                  "selection": {"metric": "win_rate"}, "execution": {"delay": 3600}},
                         "locations": ["d2"]}, rows)
    report = build_cases_floor_report([second, first], [], entries_count=2, orders_count=0)
    assert [row["case_id"] for row in report["cases"]] == ["z-id", "a-id"]
