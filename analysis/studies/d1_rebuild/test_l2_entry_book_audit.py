from __future__ import annotations

import gzip
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytest

from analysis.studies.d1_rebuild import l2_entry_book_audit as audit

ROOT = Path(__file__).resolve().parents[3]
LEDGER = ROOT / "analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz"
EVIDENCE = ROOT / "analysis/metrics_v2/candidate_clock_20261025/candidate_clock_evidence_20261025.json.gz"


def book(asset="A", market="0xc", asks=(("0.95", "50"), ("0.99", "500")), bids=(("0.90", "10"),), ts=1_000_000):
    return {"asset_id": asset, "market": market, "timestamp": str(ts * 1000),
            "asks": [{"price": p, "size": s} for p, s in asks],
            "bids": [{"price": p, "size": s} for p, s in bids]}


def snap(captured, book_ts, best_ask=0.95):
    return {"market": "0xc", "captured_ts": captured, "book_ts": book_ts,
            "asks": [(best_ask, 1000.0)], "best_ask": best_ask, "best_bid": 0.9}


def test_error_payload_is_no_book_not_an_empty_book():
    assert audit.book_state({"error": "No orderbook exists for the requested token id"}) is None
    empty = audit.book_state(book(asks=(), bids=()))
    assert empty["best_ask"] is None and empty["asks"] == []


def test_vwap_walks_asks_up_to_one_and_needs_full_depth():
    asks = audit.book_state(book(asks=(("0.99", "500"), ("0.95", "50"))))["asks"]
    # $47.50 at 0.95 (50 shares), then $52.50 at 0.99.
    assert audit.vwap(asks) == pytest.approx(100 / (50 + 52.5 / 0.99))
    assert audit.vwap([(0.95, 10.0)]) is None
    assert audit.depth_usd(asks, 0.95) == pytest.approx(47.5)


def test_both_clock_rule_rejects_stale_books_that_capture_only_rule_accepts():
    target = 10_000
    stale = snap(target + 5, target - 900)
    fresh = snap(target + 40, target + 30)
    assert audit.select_snapshot([stale], target, "both_clocks", 60) is None
    assert audit.select_snapshot([stale], target, "capture_clock_only", 60) is stale
    assert audit.select_snapshot([stale, fresh], target, "both_clocks", 60) is fresh
    assert audit.select_snapshot([snap(target + 61, target + 61)], target, "both_clocks", 60) is None


def test_snapshot_ties_go_to_the_earlier_capture():
    target = 10_000
    before, after = snap(target - 20, target - 20), snap(target + 20, target + 20)
    assert audit.select_snapshot([after, before], target, "both_clocks", 60) is before


def test_outcome_flags_compare_the_book_with_stub_and_leader_prices():
    follow = {"stub_fill": 0.91, "leader_price": 0.995, "payout": 1.0, "target_ts": 0}
    outcome = audit.follow_outcome(follow, snap(0, 0, best_ask=0.97))
    assert not outcome["best_ask_at_or_below_stub"]
    assert outcome["best_ask_at_or_below_leader_fill"]
    assert outcome["ask_gap_vs_stub_cents"] == pytest.approx(6.0)
    assert outcome["executable_return_pct"] == pytest.approx(100 * (1 / 0.97 - 1))


def write_gz(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def test_file_selection_trusts_labels_only_after_the_scramble_fix(tmp_path):
    early = tmp_path / "daily/2026-06-12-06/clob/x-market__1111111111111111.json.gz"
    late_target = tmp_path / "daily/2026-06-20-06/clob/a-2.5-goals__2222222222222222.json.gz"
    late_other = tmp_path / "daily/2026-06-20-06/clob/b-market__3333333333333333.json.gz"
    holders = tmp_path / "daily/2026-06-20-06/holders/x.json.gz"
    live_comment = tmp_path / "live/2026-07-01/1/slug/_comments.jsonl.gz"
    for path in (early, late_target, late_other, holders, live_comment):
        write_gz(path, [])
    files, counts = audit.corpus_files(tmp_path, {"2222222222222222"})
    assert files == sorted([early, late_target])
    assert counts["daily_skipped_by_trusted_label"] == 1


def test_scan_keys_books_by_their_own_asset_and_counts_missing_books(tmp_path):
    target_time = 1_781_000_000
    captured = datetime.fromtimestamp(target_time, timezone.utc).isoformat()
    later = datetime.fromtimestamp(target_time + 86_400, timezone.utc).isoformat()
    a, b = "111", "222"
    path = tmp_path / "f.json.gz"
    write_gz(path, [
        # Scrambled: labeled b, but the book is a's.
        {"captured_at": captured, "token_id": b, "book": book(asset=a, ts=target_time)},
        # Error payload labeled a near the target: counted, never treated as an empty book.
        {"captured_at": captured, "token_id": a, "book": {"error": "no orderbook"}},
        # a's book, but far from any target time.
        {"captured_at": later, "token_id": a, "book": book(asset=a)},
    ])
    audit.init_worker({a: [target_time]}, 300)
    found, counts = audit.scan_file(str(path))
    assert [(asset, captured_ts) for asset, _, captured_ts, *_ in found] == [(a, target_time)]
    assert counts["no_book_returned_near_target"] == 1 and counts["kept"] == 1


@pytest.mark.skipif(not (LEDGER.exists() and EVIDENCE.exists()), reason="frozen inputs not present")
def test_follow_set_reproduces_the_published_days_1_60_results():
    follows = audit.load_follows(LEDGER, EVIDENCE)
    assert len(follows) == 1470
    assert Counter(len(f["token"]) > 20 for f in follows)[True] == 1470
