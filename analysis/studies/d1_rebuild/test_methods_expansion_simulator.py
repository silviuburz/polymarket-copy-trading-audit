from __future__ import annotations

from dataclasses import asdict
from types import SimpleNamespace
import gzip
import json
import sqlite3

import pytest

from analysis.studies.d1_rebuild.methods_expansion_simulator import (
    Execution, Selection, mean_interval, price_gate, return_summary, simulate,
    Context,
)
from analysis.studies.d1_rebuild.methods_expansion_build import economics_db
from analysis.studies.d1_rebuild.oos_sqlite_study import open_event_db
from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records, candidate_writer
from analysis.studies.d1_rebuild.methods_expansion_runner import baseline_parity, d2_configs, early_exit


def candidate(identity=1, **changes):
    row = {
        "event_id": identity, "unit": 1, "action_ts": 100 + identity, "day": 0,
        "asset": "123", "conditionId": f"condition{identity}", "label": "Yes", "side": "BUY",
        "leader_price": .5, "leader_size": 100, "resolution_status": 3,
        "resolution_ts": 10000, "payout": 1.0, "clock_source": "polygon_condition_resolution",
        "rank_ts": 100, "score_count": 10, "prior_buys": 5, "spell": 1, "spell_start": 100,
    }
    row.update(changes)
    return row


class ContextStub:
    arm = "test"
    wallets = {1: "wallet"}
    source_digest = "fixture"
    economic_digest = "fixture"
    clock_overlay_digest = "fixture"
    entity_digest = None

    def __init__(self, rows):
        self.rows = rows

    def select(self, config):
        return "plan", {"slots": [
            {"day": 0, "unit": 1, "score_count": 10, "buy_count": 5, "trailing_buys": 5, "rank_ts": 100},
        ], "days": [0], "eligible_counts": [1], "left_truncated_lookback_days": 0,
            "trade_history_start_ts": 0, "config": asdict(config)}

    def candidates(self, identity, start, end):
        return (row for row in self.rows if start <= row["action_ts"] <= end)


def quote(asset, target, condition_id):
    return {"t": target, "p": .49, "source": "history"}


def test_price_gates_have_distinct_fill_and_mid_definitions():
    assert not price_gate("G1_fill_le_leader", .5, .5)
    assert price_gate("G2_mid_le_leader", .5, .5)
    assert price_gate("G3_drift_le_2c", .519, .5)
    assert not price_gate("G5_flat_band", .51, .5)


def test_all_empty_and_single_leader_intervals_are_explicit():
    assert mean_interval([], [])["mean_pct"] is None
    result = mean_interval([10, -5], [1, 1])
    assert result["ci95"] == [None, None]
    assert result["interval_status"] == "fewer_than_two_leaders"


def test_equal_leader_mean_does_not_inherit_event_weights():
    rows = [{"unit": 1, "return_pct": 100}] * 9 + [{"unit": 2, "return_pct": -100}]
    result = return_summary(rows)
    assert result["mean_pct"] == 80
    assert result["equal_leader"]["mean_pct"] == 0
    assert result["top_2_share"] == 1


@pytest.mark.parametrize("horizon, counts", [
    (60, [2, 2]),
    (120, [2, 2, 4, 5]),
    (150, [2, 2, 4, 5, 6]),
])
def test_cumulative_cutoffs_preserve_caps_boundaries_and_original_windows(
        tmp_path, monkeypatch, horizon, counts):
    from analysis.studies.d1_rebuild import methods_expansion_runner as runner
    start, day = runner.START, runner.DAY
    points = [
        (5, 1, "repeated"),
        (30 * day - 1, 2, "before30"),
        (30 * day, 1, "repeated"),
        (60 * day + 5, 2, "during90"),
        (90 * day - 1, 3, "before90"),
        (90 * day, 1, "after90"),
        (150 * day - 1, 3, "before150"),
        (150 * day, 1, "after150"),
    ]
    rows = [
        candidate(index, unit=unit, conditionId=condition, action_ts=start + offset,
                  day=(start + offset) // day, rank_ts=start,
                  resolution_ts=start + 200 * day, spell_start=start,
                  payout=1.0 if unit == 1 else 0.0)
        for index, (offset, unit, condition) in enumerate(points, 1)
    ]
    context = ContextStub(rows)
    context.arm, context.start, context.end = (
        f"prospective{horizon}", start, start + horizon * day - 1)
    context.wallets = {1: "first", 2: "second", 3: "third"}
    client = SimpleNamespace(
        producer_sha256="fixture", dependency_fingerprint="fixture",
        prefetch_candidates=lambda rows, delay: None,
        get_price_at=lambda asset, target, **kwargs: quote(asset, target, kwargs["condition_id"]),
    )
    monkeypatch.setattr(runner, "baseline_parity", lambda *args: {"passed": True})
    result = runner.d1(context, client, tmp_path, {}, [], {})
    checkpoints = result["cumulative_checkpoints"]
    assert [row["full_support"]["n"] for row in checkpoints] == counts
    assert [row["full_support"]["mean_pct"] for row in checkpoints] == pytest.approx(
        [0., 0., -50., -20., -100 / 3][:len(counts)])
    assert checkpoints[1]["candidate_count"] == 3
    assert checkpoints[1]["full_support"]["n"] == checkpoints[0]["full_support"]["n"]
    original_labels = [
        f"cumulative_{days}d" for days in (60, 120, 150) if days <= horizon
    ] + [f"prospective_block_{block}" for block in range(1, horizon // 30 + 1)]
    for days in (120, 150):
        if days <= horizon:
            original_labels.extend((f"days61_to_{days}_carried_cap", f"days61_to_{days}_reset_cap"))
    assert [row["label"] for row in result["windows"]] == original_labels
    first_block = next(row for row in result["windows"] if row["label"] == "prospective_block_1")
    assert checkpoints[0]["full_support"] == first_block["full_support"]


def test_first_m_counts_accepted_follows_not_candidates(tmp_path):
    rows = [candidate(1, resolution_ts=200), candidate(2), candidate(3)]
    result = simulate(ContextStub(rows), Selection(), Execution(cap_scope="lifetime", first_m=1),
                      quote, 0, 100000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 1
    assert result["first_exit"]["settlement_proximity"] == 1
    assert result["first_exit"]["lifetime_first_m_exhausted"] == 1


def test_missing_quote_does_not_silently_free_the_follow_cap(tmp_path):
    rows = [candidate(1, conditionId="same"), candidate(2, conditionId="same")]
    calls = 0

    def unavailable_first(asset, target, condition_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("unavailable source")
        return quote(asset, target, condition_id)

    result = simulate(ContextStub(rows), Selection(), Execution(), unavailable_first,
                      0, 100000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 0
    assert result["first_exit"]["unknown_prior_follow_cap"] == 1
    assert not result["policy_coverage_complete"]


def test_post_settlement_price_is_rejected_even_with_a_profitable_payout(tmp_path):
    result = simulate(ContextStub([candidate()]), Selection(), Execution(),
                      lambda *args, **kwargs: {"t": 10000, "p": .1, "source": "history"},
                      0, 100000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 0
    assert result["first_exit"]["no_quote_before_common_settlement"] == 1


def test_global_condition_side_cap_remains_after_spell_reentry(tmp_path):
    result = simulate(ContextStub([
        candidate(1, conditionId="same"),
        candidate(2, conditionId="same", spell=2),
    ]), Selection(), Execution(cap_scope="spell", first_m=1), quote,
        0, 100000, evidence_dir=tmp_path)
    assert result["raw_accepted"] == 1
    assert result["first_exit"]["cap_suppressed"] == 1


@pytest.fixture
def indexed_sources(tmp_path):
    path = tmp_path / "source.sqlite"
    db = open_event_db(path)
    origin = 1779494400
    db.executemany("INSERT INTO metadata VALUES (?,?)", [
        ("start_ts", str(origin)), ("end_ts", str(origin + 86400 - 1)),
        ("score_since_ts", str(origin - 90 * 86400)),
    ])
    for unit, wallet in ((1, "wallet-a"), (2, "wallet-b")):
        db.execute("""INSERT INTO source_wallets(wallet_id,wallet,artifact,complete,n_trades,n_closed_positions,
            positions_seen,positions_usable,positions_missing_condition,positions_missing_clock,positions_missing_outcome)
            VALUES (?,?,?,1,1,1,1,1,0,0,0)""", (unit, wallet, "source.json.gz"))
        db.execute("INSERT INTO resolution_events VALUES (?,?,?,?,?,?)",
                   (unit, unit, origin - 1 if unit == 1 else origin, .1 if unit == 1 else .01, 1, .2))
        db.execute("""INSERT INTO trade_events(event_id,wallet_id,ts,asset,condition_id,outcome_side,side,
            leader_price,leader_size,resolution_status,resolution_ts,outcome,clock_source)
            VALUES (?,?,?,'123','condition','Yes','BUY',.5,100,3,?,1,'polygon_condition_resolution')""",
                   (unit, unit, origin + unit - 1, origin + 10000))
    db.commit()
    db.close()
    econ_path = tmp_path / "economics.sqlite"
    econ = economics_db(econ_path)
    for unit in (1, 2):
        econ.execute("INSERT INTO score_economics VALUES (?,?, 'condition','123',.5,20,100,50,'fixture')", (unit, unit))
    econ.commit()
    econ.close()
    return path, econ_path, origin


def test_source_projection_ranks_only_strictly_prior_resolution_rows(tmp_path, indexed_sources):
    path, econ_path, origin = indexed_sources
    overlay = tmp_path / "clock_overlay.json"
    overlay.write_text(json.dumps({"conditions": {}, "score_rows": {"prospective": []}}), encoding="utf-8")
    context = Context(path, econ_path, tmp_path / "context", "fixture", clock_overlay=overlay)
    identity, selection = context.select(Selection(minimum=1, top_k=1))
    assert [row["unit"] for row in selection["slots"]] == [1]
    assert [row["unit"] for row in context.candidates(identity, origin, origin + 86399)] == [1]
    context.db.close()


def test_verified_clock_overlay_changes_scoring_without_mutating_input(tmp_path, indexed_sources):
    path, econ_path, origin = indexed_sources
    overlay = tmp_path / "clock_overlay.json"
    overlay.write_text(json.dumps({
        "conditions": {}, "score_rows": {"prospective": [
            {"resolution_id": 1, "unit": 1, "original_ts": origin - 1,
             "corrected_ts": origin + 1, "usable": True},
        ]},
    }), encoding="utf-8")
    context = Context(path, econ_path, tmp_path / "context", "fixture", clock_overlay=overlay)
    _, selection = context.select(Selection(minimum=1, top_k=1))
    assert selection["slots"] == []
    with sqlite3.connect(path) as source:
        assert source.execute("SELECT resolution_ts FROM resolution_events WHERE resolution_id=1").fetchone()[0] == origin - 1
    context.db.close()


def test_protocol_entity_is_not_ranked_as_an_inactive_user(tmp_path, indexed_sources):
    path, econ_path, origin = indexed_sources
    with sqlite3.connect(path) as source:
        source.execute("UPDATE resolution_events SET resolution_ts=? WHERE resolution_id=2", (origin - 1,))
    overlay = tmp_path / "clock_overlay.json"
    overlay.write_text(json.dumps({"conditions": {}, "score_rows": {"prospective": []}}), encoding="utf-8")
    entities = tmp_path / "entities.json"
    entities.write_text(json.dumps({"excluded_wallets": {"wallet-b": {"reason": "protocol"}}}), encoding="utf-8")
    context = Context(path, econ_path, tmp_path / "context", "fixture", clock_overlay=overlay,
                      entity_exclusions=entities)
    _, selection = context.select(Selection(minimum=1, top_k=1))
    assert [row["unit"] for row in selection["slots"]] == [1]
    assert selection["eligible_counts"] == [1]
    context.db.close()


def test_historical_reconciliation_aligns_common_keys_after_an_added_follow(tmp_path):
    rows = [{**candidate(index), "first_exit": "accepted", "source": "history", "return_pct": value}
            for index, value in ((1, 10.0), (2, 999.0), (3, 20.0))]
    path = tmp_path / "historical.json.gz"
    with candidate_writer(path, {"case": {}}) as append:
        for row in rows:
            append(row)
    frozen = [{"trade_ts": row["action_ts"], "leader_wallet": "wallet",
               "conditionId": row["conditionId"], "outcome_side": "Yes",
               "follower_return_pct": row["return_pct"]} for row in (rows[0], rows[2])]
    result = baseline_parity(SimpleNamespace(arm="historical", wallets={1: "wallet"}, entity_digest="verified"),
                             {"evidence_file": path.name}, tmp_path, frozen)
    assert not result["passed"]
    assert result["added_follow_keys"] == 1 and result["removed_follow_keys"] == 0
    assert result["maximum_recorded_serialization_return_difference_pp"] == 0


def test_carried_unknown_cap_is_not_reported_as_complete_coverage(tmp_path):
    def earlier_unavailable(asset, target, condition_id):
        if target == 3701:
            raise RuntimeError("unavailable earlier response")
        return quote(asset, target, condition_id)

    result = simulate(ContextStub([candidate(1, conditionId="same"), candidate(2, conditionId="same")]),
                      Selection(), Execution(), earlier_unavailable, 102, 100000,
                      evidence_dir=tmp_path, carry_from=0)
    assert result["first_exit"] == {"unknown_prior_follow_cap": 1}
    assert not result["policy_coverage_complete"]
    assert len(list(candidate_records(tmp_path / result["evidence_file"]))) == 1


def test_nonfinite_quote_timestamp_is_explicitly_rejected(tmp_path):
    result = simulate(ContextStub([candidate()]), Selection(), Execution(),
                      lambda *args, **kwargs: {"t": float("nan"), "p": .1, "source": "history"},
                      0, 100000, evidence_dir=tmp_path)
    assert result["first_exit"] == {"invalid_quote_timestamp": 1}


def test_streamed_evidence_is_valid_json_and_round_trips(tmp_path):
    path = tmp_path / "evidence.json.gz"
    with candidate_writer(path, {"case": {"arm": "fixture"}}) as append:
        append({"event_id": 1})
        append({"event_id": 2})
    assert list(candidate_records(path)) == [{"event_id": 1}, {"event_id": 2}]
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        assert json.load(handle)["candidate_records"] == [{"event_id": 1}, {"event_id": 2}]


def test_fixed_identification_grid_has_all_unique_combinations():
    rows = d2_configs()
    assert len(rows) == len(set(rows)) == 116
    assert Selection("stake_roi", 180, 25, 25, True) in rows
    assert Selection("win_rate", 90, 1, 10, False) in rows
    assert not any(row.metric == "brier" and row.minimum == 1 for row in rows)


@pytest.mark.parametrize("with_exact_sell", [False, True])
def test_sell_mirroring_uses_exact_token_and_reports_tape_censoring(tmp_path, with_exact_sell):
    db = sqlite3.connect(tmp_path / "trades.sqlite")
    db.execute("""CREATE TABLE trades(unit INTEGER,condition_id TEXT,asset TEXT,label TEXT,
        side TEXT,ts INTEGER,event_id INTEGER,leader_price REAL)""")
    row = {**candidate(), "first_exit": "accepted", "source": "history", "fill": .5,
           "mid": .49, "return_pct": 100, "observation_ts": 101, "target_ts": 101,
           "resolution_ts": 10000 if with_exact_sell else 20000}
    if with_exact_sell:
        db.executemany("INSERT INTO trades VALUES (1,'condition1',?,'Yes','SELL',?,?,.6)",
                       [("wrong-token", 200, 2), ("123", 300, 3)])
    db.commit()
    path = tmp_path / "baseline.json.gz"
    with candidate_writer(path, {"case": {}}) as append:
        append(row)
    baseline = {"case_id": "fixture", "evidence_file": path.name}
    client = SimpleNamespace(get_price_at=lambda asset, target, **kwargs: {
        "t": target, "p": .6, "source": "v2_history"})
    result = early_exit(SimpleNamespace(db=db, end=10000), baseline, tmp_path, client)
    if with_exact_sell:
        assert result["mirror_first_sell"]["full_support"]["mean_pct"] == pytest.approx(18)
        assert result["exit_quote_sources"] == {"v2_history": 1}
    else:
        assert result["sell_tape_censored_before_settlement"] == 1
        assert result["mirror_first_sell"]["full_support"]["n"] == 0
    db.close()
