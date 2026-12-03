from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from analysis.studies.d1_rebuild.candidate_clock_audit import (
    ArchivedQuotes, CacheUnavailable, canonical_hash, candidate_group, contained_source_path, extract_frame,
    path_outcomes, positive_integer, record_decision, reference_sample,
)


def candidate(sequence=1, **changes):
    row = {
        "sequence": sequence, "leader_unit": 1, "conditionId": "condition",
        "outcome_side": "Yes", "side": "BUY", "raw_index": 0,
        "score_resolution_ts": 9, "ranking_ts": 10, "trade_ts": 11, "entry_ts": 3611,
        "reference_resolution_ts": 5000, "wallet_close_ts": 5000,
        "reference_payouts": [1.0, 0.0], "store_outcome": 1.0,
        "store_status": 3, "reference_join": "verified",
        "quote": {"status": "available", "timestamp": 4000, "price": 0.5, "source": "history"},
    }
    row.update(changes)
    return row


def test_temporal_equality_at_settlement_is_rejected():
    row = candidate(wallet_close_ts=4000)
    assert record_decision(row, "wallet") is False
    assert record_decision(row, "common") is True
    assert candidate_group(row) == "changed_decision"


def test_different_clock_can_pass_time_and_schema_but_not_reference_check():
    row = candidate(wallet_close_ts=6000)
    assert record_decision(row, "wallet", "timestamp") is True
    assert record_decision(row, "wallet", "schema") is True
    assert record_decision(row, "wallet", "reference") is False
    assert candidate_group(row) == "agreement"


def test_missing_clock_is_unknown_not_an_accepted_reference():
    row = candidate(wallet_close_ts=None)
    assert record_decision(row, "wallet") is None
    assert candidate_group(row) == "ambiguous_reference"


def test_missing_quote_cache_is_not_a_known_empty_observation():
    unknown = candidate(quote={"status": "unavailable"})
    empty = candidate(quote={"status": "no_observation"})
    assert record_decision(unknown, "common") is None
    assert record_decision(empty, "common") is False
    assert record_decision(candidate(reference_resolution_ts=3611, quote={"status": "unavailable"}), "common") is False


def test_invalid_fill_is_rejected_after_timestamp_checks():
    row = candidate(quote={"status": "available", "timestamp": 4000, "price": 1.0, "source": "history"})
    assert record_decision(row, "common", "timestamp") is True
    assert record_decision(row, "common", "schema") is False
    assert record_decision(row, "common") is False


def test_reconstruction_paths_keep_their_own_cap_states():
    rows = [
        candidate(wallet_close_ts=4000),
        candidate(2, wallet_close_ts=6000),
    ]
    assert [row["status"] for row in path_outcomes(rows, "common")] == ["accepted", "suppressed"]
    assert [row["status"] for row in path_outcomes(rows, "wallet")] == ["rejected", "accepted"]


def test_unknown_earlier_acceptance_is_not_silently_skipped():
    rows = [
        candidate(wallet_close_ts=None),
        candidate(2),
        candidate(3),
    ]
    assert [row["status"] for row in path_outcomes(rows, "wallet")] == [
        "unknown_evidence", "unknown_prior_cap", "suppressed",
    ]


def test_known_rejection_does_not_consume_cap():
    rows = [candidate(wallet_close_ts=4000), candidate(2)]
    assert [row["status"] for row in path_outcomes(rows, "wallet")] == ["rejected", "accepted"]


@pytest.mark.parametrize("value", [None, True, False, "12.5", 12.5, -1, "0"])
def test_bad_clock_values_are_not_truncated_or_defaulted(value):
    assert positive_integer(value) is None


def test_reference_sample_is_deterministic_disjoint_and_does_not_reallocate():
    rows = [candidate(i + 1, conditionId=f"c{i}") for i in range(12)]
    rows.append(candidate(13, conditionId="changed", wallet_close_ts=4000))
    spec = {"independent_reference_sample": {
        "groups_in_priority_order": ["changed_decision", "ambiguous_reference", "agreement"],
    }}
    sample = reference_sample(rows, spec)
    assert sample == reference_sample(list(reversed(rows)), spec)
    assert len(sample) == 11
    assert sum(row["group"] == "changed_decision" for row in sample) == 1
    assert len({row["conditionId"] for row in sample}) == len(sample)


def quote_roots(tmp_path):
    roots = [tmp_path / "first", tmp_path / "second"]
    for root in roots:
        root.mkdir()
    return roots


def write_cache(root, kind, key, payload):
    path = root / "analysis/data" / kind / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_offline_query_requires_every_original_history_window(tmp_path, monkeypatch):
    client = ArchivedQuotes(quote_roots(tmp_path))
    monkeypatch.setattr(client._session, "request", lambda *args, **kwargs:
                        pytest.fail("a quote audit must never request live data"))
    asset, target = "12345", 1779494400 + 30
    windows = client._history_windows(target, target + 7 * 86400)
    key = client._cache_path(asset, *windows[0])
    write_cache(client.roots[0], "price_history", Path(key).name,
                [{"t": target + 1, "p": 0.5}])
    assert client.lookup(asset, "condition", target)["status"] == "unavailable"


def test_conflicting_duplicate_quote_caches_are_explicit_errors(tmp_path):
    client = ArchivedQuotes(quote_roots(tmp_path))
    for root, price in zip(client.roots, (0.5, 0.6), strict=True):
        write_cache(root, "price_history", "example.json", [{"t": 1, "p": price}])
    with pytest.raises(ValueError, match="conflicting"):
        client.read_archived("price_history", "example.json")


def test_missing_archived_cache_raises_specific_unavailability(tmp_path):
    client = ArchivedQuotes(quote_roots(tmp_path))
    with pytest.raises(CacheUnavailable):
        client.read_archived("price_history", "absent.json")


def test_canonical_hash_preserves_ordered_candidate_identity():
    assert canonical_hash([1, 2]) != canonical_hash([2, 1])


def test_author_data_replay_can_relocate_captured_absolute_paths(tmp_path):
    assert contained_source_path(tmp_path, Path("/old/host/analysis/data/wallet.json.gz")) == (
        tmp_path / "analysis/data/wallet.json.gz"
    ).resolve()
    assert contained_source_path(tmp_path, Path(r"C:\old\analysis\data\wallet.json.gz")) == (
        tmp_path / "analysis/data/wallet.json.gz"
    ).resolve()
    with pytest.raises(ValueError, match="contained"):
        contained_source_path(tmp_path, Path("../outside.json"))


def test_frame_ranking_excludes_equal_time_resolutions_and_short_histories(tmp_path):
    path = tmp_path / "frozen.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE source_wallets(wallet_id INTEGER, wallet TEXT, artifact TEXT, complete INTEGER);
            CREATE TABLE resolution_events(resolution_id INTEGER PRIMARY KEY, wallet_id INTEGER,
                                           resolution_ts INTEGER, brier REAL);
            CREATE TABLE trade_events(event_id INTEGER, wallet_id INTEGER, ts INTEGER, asset TEXT,
                                      condition_id TEXT, outcome_side TEXT, side TEXT, leader_price REAL,
                                      leader_size REAL, resolution_status INTEGER, resolution_ts INTEGER,
                                      outcome REAL, clock_source TEXT);
        """)
        for unit, wallet in enumerate(("late", "ranked", "few"), 1):
            connection.execute("INSERT INTO source_wallets VALUES (?,?,?,1)", (unit, wallet, "raw.json.gz"))
            count = 9 if wallet == "few" else 10
            timestamp = 10000 if wallet == "late" else 9999
            for _ in range(count):
                connection.execute(
                    "INSERT INTO resolution_events(wallet_id,resolution_ts,brier) VALUES (?,?,?)",
                    (unit, timestamp, 0.1),
                )
            connection.execute(
                "INSERT INTO trade_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (unit, unit, 9999 + unit, "123", "condition", "Yes", "BUY",
                 0.5, 10.0, 3, 20000, 1.0, "chain"),
            )
    frame, _ = extract_frame(path)
    assert [row["store_event_id"] for row in frame] == [2]
    assert frame[0]["ranking_ts"] == 10000
    assert frame[0]["score_position_count"] == 10
