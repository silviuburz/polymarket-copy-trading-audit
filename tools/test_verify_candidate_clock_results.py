from __future__ import annotations

import gzip
import json

from tools.verify_candidate_clock_results import acceptance_path, compare_replay, decision, return_pct


def row(sequence, *, wallet_clock=5000, quote_status="available", timestamp=4000, price=0.5):
    return {
        "sequence": sequence, "leader_unit": 1, "conditionId": "condition", "outcome_side": "Yes",
        "side": "BUY", "store_status": 3, "score_resolution_ts": 9, "ranking_ts": 10,
        "trade_ts": 11, "entry_ts": 3611, "reference_resolution_ts": 5000,
        "wallet_close_ts": wallet_clock, "store_outcome": 1.0, "raw_index": 0,
        "reference_payouts": [1.0, 0.0], "reference_join": "verified",
        "quote": {"status": quote_status, "timestamp": timestamp, "price": price, "source": "history"},
    }


def test_independent_verifier_preserves_unknown_cap_effects():
    candidates = [row(1, wallet_clock=None), row(2), row(3)]
    assert acceptance_path(candidates, "wallet") == [
        "unknown_evidence", "unknown_prior_cap", "suppressed",
    ]
    assert acceptance_path(candidates, "common") == ["accepted", "suppressed", "suppressed"]


def test_clock_substitution_and_schema_are_distinct_checks():
    candidate = row(1, wallet_clock=6000)
    assert decision(candidate, "wallet", "schema") is True
    assert decision(candidate, "wallet", "reference") is False
    assert decision(row(1, wallet_clock=4000), "wallet") is False


def test_missing_cache_does_not_become_known_rejection():
    assert decision(row(1, quote_status="unavailable"), "wallet") is None
    assert decision(row(1, quote_status="no_observation"), "wallet") is False


def test_event_return_uses_binary_payout_and_declared_premium():
    candidate = row(1, price=0.49)
    assert return_pct(candidate) == 100.0
    candidate["store_outcome"] = 0.0
    assert return_pct(candidate) == -100.0


def test_raw_replay_comparison_checks_facts_not_only_matching_totals(tmp_path):
    paths = []
    for name, kind in (("canonical", "metrics_v2"), ("replay", "validation")):
        directory = tmp_path / "analysis" / kind / name
        directory.mkdir(parents=True)
        evidence = directory / "evidence.json.gz"
        with gzip.open(evidence, "wt", encoding="utf-8") as handle:
            json.dump({"candidates": [{"sequence": 1}]}, handle)
        path = directory / "candidate_clock_audit_20261025.json"
        path.write_text(json.dumps({
            "results": {"accepted": 1},
            "evidence": {"path": evidence.relative_to(tmp_path).as_posix()},
        }), encoding="utf-8")
        paths.append(path)
    assert all(row["passed"] for row in compare_replay(*paths))
    evidence = paths[1].parent / "evidence.json.gz"
    with gzip.open(evidence, "wt", encoding="utf-8") as handle:
        json.dump({"candidates": [{"sequence": 2}]}, handle)
    result = compare_replay(*paths)
    assert result[0]["passed"]
    assert not result[1]["passed"]
