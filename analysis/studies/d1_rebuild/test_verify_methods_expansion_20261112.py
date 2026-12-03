from __future__ import annotations

import math
import json
import sqlite3
from pathlib import Path

import pytest

from analysis.studies.d1_rebuild.methods_expansion_common import sha256_file, atomic_json, write_gzip
from analysis.studies.d1_rebuild.methods_expansion_simulator import Execution, Selection, simulate
from analysis.studies.d1_rebuild.test_methods_expansion_simulator import ContextStub, candidate, quote
from analysis.studies.d1_rebuild.verify_methods_expansion_20261112 import (
    check_case, returns, verify_extension_sources, END60,
    verify_offline_replay,
)


def test_independent_cluster_calculation_matches_a_hand_solved_two_leader_case():
    rows = [{"unit": 1, "return_pct": 10.0}, {"unit": 1, "return_pct": 0.0},
            {"unit": 2, "return_pct": -10.0}]
    result = returns(rows)
    radius = (20 / 3) * math.tan(.475 * math.pi)
    assert result["mean_pct"] == 0
    assert result["ci95"] == pytest.approx([-radius, radius])
    assert result["equal_leader"]["mean_pct"] == -2.5
    assert result["effective_hhi"] == pytest.approx(9 / 5)


def test_changed_summary_number_fails_independent_evidence_recalculation(tmp_path):
    overlay = tmp_path / "STRICT_CLOCK_RECONCILIATION.json"
    overlay.write_text("{}", encoding="utf-8")
    context = ContextStub([candidate()])
    context.clock_overlay_digest = sha256_file(overlay)
    directory = tmp_path / "evidence/test"
    directory.mkdir(parents=True)
    result = simulate(context, Selection(), Execution(), quote, 0, 100000, evidence_dir=directory)
    selection = context.select(Selection())[1]
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("analysis.studies.d1_rebuild.verify_methods_expansion_20261112.selection_for",
                            lambda *args: selection)
        assert check_case(tmp_path, result)["accepted_rows"] == 1
        result["full_support"]["mean_pct"] += .5
        with pytest.raises(AssertionError, match="mean_pct"):
            check_case(tmp_path, result)


@pytest.mark.parametrize("changed", ("brier", "purchase_cost_proxy"))
def test_extension_audit_checks_new_scores_and_economics_against_raw_positions(tmp_path, changed):
    data, derived = tmp_path / "analysis/data", tmp_path / "derived"
    data.mkdir(parents=True)
    derived.mkdir()
    timestamp = END60 + 10
    with sqlite3.connect(data / "oos_event_store_60d_v1.sqlite") as baseline:
        baseline.executescript("""
            CREATE TABLE source_wallets(wallet TEXT,wallet_id INTEGER,n_trades INTEGER);
            INSERT INTO source_wallets VALUES ('wallet',1,0);
            CREATE TABLE trade_events(event_id INTEGER PRIMARY KEY,wallet_id INTEGER,ts INTEGER,
                asset TEXT,condition_id TEXT,outcome_side TEXT,side TEXT,leader_price REAL,
                leader_size REAL,resolution_status INTEGER,resolution_ts INTEGER,outcome REAL,clock_source TEXT);
            CREATE TABLE resolution_events(resolution_id INTEGER PRIMARY KEY,wallet_id INTEGER,
                resolution_ts INTEGER,brier REAL,won REAL,return_per_dollar REAL);
        """)
        with sqlite3.connect(derived / "oos_event_store_150d_v1.sqlite") as target:
            baseline.backup(target)
    with sqlite3.connect(derived / "condition_resolution_map_150d.sqlite") as db:
        db.execute("""CREATE TABLE condition_records(condition_id TEXT,usable INTEGER,resolution_ts INTEGER,
            clock_source TEXT,outcomes_json TEXT,outcomes_by_index_json TEXT)""")
        db.execute("INSERT INTO condition_records VALUES ('condition',1,?,'polygon_condition_resolution',?,?)",
                   (timestamp, '{"Yes":1,"No":0}', "[1,0]"))
    economic_schema = """CREATE TABLE score_economics(resolution_id INTEGER,wallet_id INTEGER,
        condition_id TEXT,asset TEXT,average_price REAL,pnl_usdc REAL,shares REAL,
        purchase_cost_proxy REAL,source_kind TEXT)"""
    for name in ("prospective_economics.sqlite", "prospective_150d_economics.sqlite"):
        with sqlite3.connect(derived / name) as db:
            db.execute(economic_schema)
    raw = tmp_path / "wallet.json.gz"
    position = {"conditionId": "condition", "asset": "123", "outcome": "Yes", "outcomeIndex": 0,
                "avgPrice": .4, "totalPnl": 60.0, "totalBought": 100.0, "purchase_cost_proxy_usdc": 40.0}
    write_gzip(raw, {"trades": [{
        "conditionId": "condition", "asset": "123", "outcome": "Yes", "outcomeIndex": 0,
        "side": "BUY", "timestamp": END60 + 1, "price": .4, "size": 100,
    }], "positions": [position, {**position, "position_identity_ambiguous": True}]})
    digest = sha256_file(raw)
    atomic_json(tmp_path / "COLLECTION_extension_final.json", {
        "records": [{"wallet": "wallet", "path": str(raw), "sha256": digest, "trades": 1}],
    })
    with sqlite3.connect(derived / "oos_event_store_150d_v1.sqlite") as db:
        db.executescript("""CREATE TABLE extension_wallets(wallet_id INTEGER,source_sha256 TEXT,
            trade_rows INTEGER,score_rows INTEGER,ambiguous_position_rows INTEGER,excluded_scores_json TEXT);
            UPDATE source_wallets SET n_trades=1;""")
        db.execute("INSERT INTO trade_events VALUES (1,1,?,'123','condition','Yes','BUY',.4,100,3,?,1,?)",
                   (END60 + 1, timestamp, "polygon_condition_resolution"))
        db.execute("INSERT INTO resolution_events VALUES (1,1,?,?,1,.6)", (timestamp, (.4 - 1) ** 2))
        db.execute("INSERT INTO extension_wallets VALUES (1,?,1,1,1,?)",
                   (digest, json.dumps({"ambiguous_lifecycle_economics": 1})))
    with sqlite3.connect(derived / "prospective_150d_economics.sqlite") as db:
        db.execute("INSERT INTO score_economics VALUES (1,1,'condition','123',.4,60,100,40,'v2_terminal_position')")
    result = verify_extension_sources(tmp_path, tmp_path)
    assert result["trades"] == result["scores"] == result["excluded_positions"] == 1
    filename, table = (("oos_event_store_150d_v1.sqlite", "resolution_events") if changed == "brier"
                       else ("prospective_150d_economics.sqlite", "score_economics"))
    with sqlite3.connect(derived / filename) as db:
        db.execute(f"UPDATE {table} SET {changed}={changed}+.5")
    with pytest.raises(AssertionError, match="extension score"):
        verify_extension_sources(tmp_path, tmp_path)


@pytest.mark.parametrize("changed", ("missing_case", "lookup_database"))
def test_offline_replay_requires_complete_evidence_and_unchanged_lookup(tmp_path, changed):
    directory = tmp_path / "replay"
    directory.mkdir()
    lookup = directory / "lookup.sqlite"
    lookup.write_bytes(b"recorded lookup")
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    quote = {"root_role": "new_clob", "filename": "quote.json.gz", "sha256": "a" * 64, "bytes": 20}
    inventory = {
        "lookup_database_file": lookup.name, "lookup_database_sha256": sha256_file(lookup),
        "quote_adapter_sha256": "adapter", "dependency_fingerprint": "dependencies",
        "used_cache_files": [quote],
    }
    inventory_path = directory / "QUOTE_INPUTS.json"
    atomic_json(inventory_path, inventory)
    atomic_json(tmp_path / "QUOTE_INPUTS_prospective150.json", inventory)
    reports, cases = [], {}
    for arm in ("prospective120", "prospective150"):
        case = {"case_id": arm, "evidence_sha256": arm + "_digest"}
        cases[arm] = case
        path = tmp_path / f"D1_{arm}.json"
        atomic_json(path, {"baseline": case, "windows": []})
        reports.append({"arm": arm, "source_report": path.name,
                        "sha256": sha256_file(path), "byte_identical": True})
    proof = {
        "status": "verified",
        "producer_sha256": sha256_file(Path(__file__).with_name("methods_expansion_replay.py")),
        "runner_sha256": sha256_file(Path(__file__).with_name("methods_expansion_runner.py")),
        "input_sha256": {str(source): sha256_file(source)}, "reports": reports,
        "evidence_sha256": {key: value["evidence_sha256"] for key, value in cases.items()},
        "quote_input_manifest": "replay/QUOTE_INPUTS.json",
        "quote_input_manifest_sha256": sha256_file(inventory_path),
    }
    atomic_json(tmp_path / "OFFLINE_BASELINE_REPLAY.json", proof)
    assert verify_offline_replay(tmp_path, cases)["fresh_evidence_cases"] == 2
    if changed == "missing_case":
        del proof["evidence_sha256"]["prospective120"]
        atomic_json(tmp_path / "OFFLINE_BASELINE_REPLAY.json", proof)
    else:
        lookup.write_bytes(b"changed lookup")
    with pytest.raises(AssertionError, match="replay evidence coverage|replay lookup database"):
        verify_offline_replay(tmp_path, cases)
