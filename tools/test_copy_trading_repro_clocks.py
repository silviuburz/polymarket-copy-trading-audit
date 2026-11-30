"""Synthetic contract fixtures for the two portable clock adapters."""
from __future__ import annotations

from array import array
import copy
import gzip
import json
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import copy_trading_repro_clocks as clocks
import prepare_copy_trading_clocks as prepare
from prepare_copy_trading_inputs import Prepare
from reproduce_copy_trading import InputContractError, read_json, sha256, write_json


def lines(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value) + "\n")


def quote(status="available", **changes):
    if status == "unavailable":
        return {"status": status, "missing_keys": ["observed-missing-window"]}
    if status == "no_observation":
        return {"status": status, "missing_keys": []}
    return {"status": status, "timestamp": 10400, "price": .49,
            "source": "history", "invalid_price": None, **changes}


def candidate(sequence=1, **changes):
    return {
        "sequence": sequence, "store_event_id": sequence, "trade_ts": 100 + sequence,
        "ranking_ts": 100, "entry_ts": 3700 + sequence, "score_resolution_ts": 99,
        "leader_unit": 1, "conditionId": "condition", "asset": "token",
        "outcome_side": "Yes", "side": "BUY", "leader_price": .4, "leader_size": 1.,
        "store_status": 3, "store_resolution_ts": 20000, "store_outcome": 1.,
        "clock_source": "polygon_condition_resolution", "score_position_count": 10,
        "event_key_sha256": str(sequence), "raw_match_count": 1, "raw_identity_count": 1,
        "raw_action_unique": True, "raw_index": 0, "wallet_close_times": [21000],
        "wallet_close_record_count": 1, "invalid_wallet_clock_rows": 0,
        "wallet_close_ts": 21000, "reference_resolution_ts": 20000,
        "reference_payouts": [1., 0.], "reference_join": "verified",
        "quote": quote("unavailable"), **changes,
    }


def update(row, observation=None):
    return {"sequence": row["sequence"], "store_event_id": row["store_event_id"],
            "event_key_sha256": row["event_key_sha256"],
            "quote": quote() if observation is None else observation}


def test_backfill_is_observation_update_not_candidate_replacement():
    base = {"candidates": [candidate()], "frozen_selection": ["1"]}
    before = copy.deepcopy(base)
    actual = clocks.apply_backfill(base, [update(base["candidates"][0])])
    assert base == before
    assert actual["candidates"][0]["quote"]["status"] == "available"
    assert actual["candidates"][0]["entry_ts"] == before["candidates"][0]["entry_ts"]


def test_missing_a1_observation_cannot_be_imputed_as_empty():
    with pytest.raises(InputContractError, match="missing recorded A1"):
        clocks.apply_backfill({"candidates": [candidate()]}, [])


def test_unreached_original_missing_quote_is_not_silently_improved():
    row = candidate(reference_resolution_ts=200, wallet_close_ts=200)
    actual = clocks.apply_backfill({"candidates": [row]}, [])
    assert actual["candidates"][0]["quote"]["status"] == "unavailable"
    with pytest.raises(InputContractError, match="outside"):
        clocks.apply_backfill({"candidates": [row]}, [update(row)])


def test_a1_wrong_identity_or_duplicate_is_fatal():
    row = candidate()
    bad = update(row)
    bad["store_event_id"] += 1
    with pytest.raises(InputContractError, match="identity"):
        clocks.apply_backfill({"candidates": [row]}, [bad])
    with pytest.raises(InputContractError, match="duplicate"):
        clocks.apply_backfill({"candidates": [row]}, [update(row), update(row)])


def test_unavailable_and_empty_are_distinct_recorded_states():
    assert clocks.validate_quote(quote("unavailable"))["status"] == "unavailable"
    assert clocks.validate_quote(quote("no_observation"))["status"] == "no_observation"
    with pytest.raises(InputContractError, match="unknown recorded"):
        clocks.validate_quote({"status": "missing"})
    with pytest.raises(InputContractError, match="missing-input"):
        clocks.validate_quote({"status": "unavailable", "missing_keys": []})
    with pytest.raises(InputContractError, match="recorded price/source"):
        clocks.validate_quote({"status": "available", "timestamp": 10, "price": .5})


def test_score_series_retains_equal_timestamp_order_and_rejects_unsorted(tmp_path):
    path = tmp_path / "scores.gz"
    lines(path, [[100, 1, 4.], [100, 1, 1.], [100, 1, 3.]])
    window = {"start_ts": 200, "end_ts": 1000, "score_since_ts": 1}
    data = clocks.load_scores(path, {1: "wallet"}, window)
    assert list(data[1][1]) == [4., 1., 3.]
    lines(path, [[101, 1, 1.], [100, 1, 2.]])
    with pytest.raises(InputContractError, match="source order"):
        clocks.load_scores(path, {1: "wallet"}, window)


def test_score_window_strict_upper_cutoff_and_inclusive_lower_bound():
    stamp = 100 * clocks.DAY
    cutoff = stamp - 90 * clocks.DAY
    series = {1: (array("q", [cutoff - 1, cutoff, *range(cutoff + 1, cutoff + 10), stamp]),
                  array("d", [1000., *([.1] * 10), 1000.]))}
    assert clocks.top_units(series, {1: "wallet"}, stamp) == [1]
    assert clocks.top_units(series, {1: "wallet"}, stamp + 1) == [1]


def test_wallet_lexical_ties_do_not_use_numeric_unit_ids():
    units = {100 - i: f"wallet-{i:02}" for i in range(11)}
    data = {unit: (array("q", range(1, 11)), array("d", [0.] * 10)) for unit in units}
    assert clocks.top_units(data, units, 1000) == list(units)[:10]


def policy_row(event, condition="condition", **changes):
    return {
        "event_id": event, "unit": 1, "trade_ts": 100 + event, "ranking_ts": 100,
        "asset": "token", "conditionId": condition, "outcome_side": "Yes",
        "store_status": 3, "common_res_ts": 20000, "wallet_close_ts": 20000,
        "outcome": 1., **changes,
    }


def call(policy, ordinal, row, observation=None):
    return {
        "policy": policy, "ordinal": ordinal, "event_id": row["event_id"],
        "asset": row["asset"], "conditionId": row["conditionId"],
        "target": row["trade_ts"] + 3600,
        "quote": quote(timestamp=row["trade_ts"] + 3600) if observation is None else observation,
    }


def test_unknown_and_empty_skip_but_accepted_fallback_consumes_cap():
    policy, clock = clocks.POLICIES[0]
    rows = [policy_row(i) for i in range(1, 5)] + [policy_row(5, "other")]
    q = clocks.PolicyQuoteTape([
        call(policy, 1, rows[0], quote("unavailable")),
        call(policy, 2, rows[1], quote("no_observation")),
        call(policy, 3, rows[2], quote(timestamp=rows[2]["trade_ts"] + 3600, source="trades")),
        call(policy, 4, rows[4]),
    ])
    decisions = []
    result, statuses = clocks.policy_path(rows, policy, clock, q, decisions.append)
    assert result["raw_accepted"] == 2 and result["direct_accepted"] == 1
    assert [row["first_exit"] for row in decisions] == [
        "recorded_unavailable", "recorded_no_observation", "accepted", "suppressed", "accepted"]
    assert statuses == {"unavailable": 1, "no_observation": 1, "available": 2}


def test_case_specific_quotes_and_cap_states_are_not_pooled():
    row = policy_row(1)
    first, second = [item[0] for item in clocks.POLICIES]
    q = clocks.PolicyQuoteTape([
        call(first, 1, row), call(second, 1, row, quote(timestamp=3701, price=.99))])
    a, _ = clocks.policy_path([row], first, "wallet_close_ts", q)
    b, _ = clocks.policy_path([row], second, "common_res_ts", q)
    assert a["direct_mean_pct"] == 100.
    assert b["direct_mean_pct"] == 0.


def test_absent_or_extra_or_reordered_quote_calls_abort():
    row = policy_row(1)
    policy, clock = clocks.POLICIES[0]
    with pytest.raises(InputContractError, match="missing"):
        clocks.policy_path([row], policy, clock, clocks.PolicyQuoteTape([]))
    q = clocks.PolicyQuoteTape([call(policy, 1, policy_row(2))])
    with pytest.raises(InputContractError, match="order/identity"):
        clocks.policy_path([row], policy, clock, q)
    q = clocks.PolicyQuoteTape([call(policy, 1, row), call(policy, 2, policy_row(2))])
    with pytest.raises(InputContractError, match="unused"):
        clocks.policy_path([row], policy, clock, q)


class FixtureBundle:
    def __init__(self, root, files, shared):
        self.root = root
        self.paths = {row["path"]: row for row in files}
        self.roles = {row["role"]: row["path"] for row in files if row.get("role")}
        self.roles.update(shared)

    def declared(self, name):
        if name not in self.paths:
            raise InputContractError("unhashed fixture file")
        path = self.root / name
        assert sha256(path) == self.paths[name]["sha256"]
        return path

    def role(self, name):
        return self.declared(self.roles[name])


def custodian_fixture(tmp_path):
    source, output = tmp_path / "source", tmp_path / "bundle"
    source.mkdir()
    units = [[100 - i, f"wallet-{i:02}"] for i in range(11)]
    common = [[100 + j, unit, i / 20] for j in range(10) for i, (unit, _) in enumerate(units)]
    wallet = [[100 + j, unit, 100. if i == 0 else (i - 1) / 20]
              for j in range(10) for i, (unit, _) in enumerate(units)]
    write_json(source / "A2_wallet_units.json", units)
    lines(source / "A2_wallet_scoring_facts.jsonl.gz", wallet)
    db = source / "events.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript("""
        CREATE TABLE metadata(key,value);
        CREATE TABLE source_wallets(wallet_id,wallet,complete);
        CREATE TABLE resolution_events(resolution_id,wallet_id,resolution_ts,brier);
        CREATE TABLE trade_events(event_id,ts,wallet_id,asset,condition_id,outcome_side,side,
                                  resolution_status,resolution_ts,outcome);
    """)
    connection.executemany("INSERT INTO metadata VALUES (?,?)", [
        ("start_ts", str(2 * clocks.DAY)), ("end_ts", str(4 * clocks.DAY - 1)),
        ("score_since_ts", "1")])
    connection.executemany("INSERT INTO source_wallets VALUES (?,?,1)", units)
    connection.executemany("INSERT INTO resolution_events VALUES (?,?,?,?)",
                           [(i + 1, unit, stamp, loss) for i, (stamp, unit, loss) in enumerate(common)])
    base, proven, trades = [], [], []
    for day in (2, 3):
        for i, (unit, wallet_key) in enumerate(units):
            event = day * 100 + i
            stamp = day * clocks.DAY + 10
            condition = f"condition-{day}-{i}"
            trades.append([event, stamp, unit, f"token-{i}", condition, "Yes", "BUY",
                           3, 20 * clocks.DAY, 1.])
            if i < 10:
                row = candidate(len(base) + 1, store_event_id=event, trade_ts=stamp,
                                ranking_ts=stamp, entry_ts=stamp + 3600, leader_unit=unit,
                                asset=f"token-{i}", conditionId=condition,
                                store_resolution_ts=20 * clocks.DAY,
                                reference_resolution_ts=20 * clocks.DAY,
                                wallet_close_ts=21 * clocks.DAY, wallet_close_times=[21 * clocks.DAY],
                                event_key_sha256=str(event), quote=quote(timestamp=stamp + 3600))
                base.append(row)
            if i > 0:
                proven.append({
                    "event_id": event, "trade_ts": stamp, "ranking_ts": stamp,
                    "entry_ts": stamp + 3600, "wallet": wallet_key, "asset": f"token-{i}",
                    "conditionId": condition, "outcome_side": "Yes", "store_status": 3,
                    "common_res_ts": 20 * clocks.DAY, "wallet_close_ts": 21 * clocks.DAY,
                    "outcome": 1.,
                })
    connection.executemany("INSERT INTO trade_events VALUES (?,?,?,?,?,?,?,?,?,?)", trades)
    connection.commit()
    connection.close()
    rows = copy.deepcopy(base)
    base[0]["quote"] = quote("unavailable")
    write_json(source / "base.json.gz", {
        "schema_version": 1, "candidates": base,
        "frozen_selection": [row["event_key_sha256"] for row in base]})
    lines(source / "after.jsonl.gz", rows)
    lines(source / "A2_wallet_candidates.jsonl.gz", proven)
    observed = [{"asset": row["asset"], "conditionId": row["conditionId"], "target": row["entry_ts"],
                 "result": quote(timestamp=row["entry_ts"])} for _, _clock in clocks.POLICIES for row in proven]
    lines(source / "observed_quote_lookups.jsonl.gz", observed)
    prep = Prepare(source, clocks.ROOT, output)
    fragment = prepare.prepare_clocks(
        prep, candidate_facts=source / "base.json.gz", backfilled_candidates=source / "after.jsonl.gz",
        wallet_exports=source, event_store=db)
    shared = prepare._copy_fact(prep, source / "base.json.gz", "candidate/base.json.gz", "candidate_facts")
    return prep, fragment, FixtureBundle(output, prep.files, {"candidate_facts": shared})


def test_custodian_and_portable_runners_recompute_complete_fixture(tmp_path):
    prep, fragment, bundle = custodian_fixture(tmp_path)
    out = tmp_path / "result"
    metrics = out / "analysis/metrics_v2"
    clocks.clock_backfill(bundle, metrics, out)
    detail = clocks.wallet_clock(bundle, metrics, out)
    result = read_json(metrics / clocks.REFERENCE_FILES["wallet_clock"][0])
    assert detail["buy_union_rows"] == 22
    assert result["n_days"] == result["days_with_changed_top10_order_or_set"] == 2
    assert result["common_selected_buy_candidates"] == result["wallet_rank_selected_buy_candidates"] == 20
    assert result["candidate_intersection"] == 18 and result["candidate_union"] == 22
    assert result["mean_daily_top10_jaccard"] == 9 / 11
    assert result["end_to_end_wallet_clock_policy"]["direct_mean_pct"] == 100.
    assert result["wallet_rank_common_admissibility_policy"]["direct_accepted"] == 20
    a1_floor = read_json(metrics / clocks.REFERENCE_FILES["clock_backfill"][1])
    assert a1_floor["modes"]["leader_fill_floor"]["conditional"]["common"]["direct_history"] == 20
    assert fragment["shared_inputs"]["candidate_facts"]["sha256"] == sha256(bundle.role("candidate_facts"))
    assert set(fragment["components"]) == {"clock_backfill", "wallet_clock"}
    assert not any("investigation_" in row["path"] for row in fragment["sources"])


def test_changed_parameter_or_support_is_not_silently_accepted(tmp_path):
    prep, fragment, bundle = custodian_fixture(tmp_path)
    index_name = bundle.roles["wallet_clock_inputs"]
    path = bundle.root / index_name
    path.chmod(0o644)
    index = read_json(path)
    index["parameters"]["minimum_resolutions"] = 1
    write_json(path, index)
    bundle.paths[index_name]["sha256"] = sha256(path)
    with pytest.raises(InputContractError, match="different fixed"):
        clocks.wallet_clock(bundle, tmp_path / "metrics", tmp_path / "out")


def test_declarations_have_no_measured_sample_counts_as_parameters():
    assert set(clocks.PARAMETERS) == {
        "lookback_days", "minimum_resolutions", "top_k", "delay_seconds",
        "premium", "return_decimal_places"}
    assert clocks.COMPONENTS["clock_backfill"]["dependencies"] == ["candidate"]
    assert clocks.COMPONENTS["wallet_clock"]["dependencies"] == []
