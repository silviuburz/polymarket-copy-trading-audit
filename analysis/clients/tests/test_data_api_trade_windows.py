from __future__ import annotations

import requests
import threading

from analysis.clients import data_api
from analysis.collectors import oos_trade_tape_v2 as oos_collector
from analysis.collectors.oos_trade_tape_v2 import (
    collect_wallet,
    artifact_summary_row,
    load_artifact_metadata_streaming,
    reconcile_artifact_completeness,
    refresh_summary_counts,
    replace_summary_row,
    reusable_artifact,
    selection_has_problems,
    stream_rewrite_closed_positions,
    select_wallets,
)


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _HTTPResponse(_Response):
    def __init__(self, status_code, payload):
        super().__init__(payload)
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected HTTP {self.status_code}")


def _trade(timestamp: int, suffix: int) -> dict:
    return {
        "transactionHash": f"0x{suffix:064x}",
        "asset": str(suffix),
        "side": "BUY",
        "timestamp": timestamp,
        "price": 0.5,
        "size": 1.0,
    }


def _position(timestamp: int, suffix: int) -> dict:
    return {
        "conditionId": f"0x{suffix:064x}",
        "asset": str(suffix),
        "outcome": "Yes",
        "timestamp": timestamp,
        "avgPrice": 0.5,
        "curPrice": 1.0,
    }


def test_get_trades_serializes_time_bounds(monkeypatch):
    captured = {}

    def fake_get(url, params=None, timeout=20):
        captured.update(params or {})
        return _Response([])

    monkeypatch.setattr(data_api, "_get", fake_get)
    data_api.get_trades(
        "0x" + "1" * 40,
        start=100,
        end=200,
        side="BUY",
        taker_only=True,
    )

    assert captured["start"] == 100
    assert captured["end"] == 200
    assert captured["side"] == "BUY"
    assert captured["takerOnly"] == "true"


def test_get_leaderboard_serializes_user_filter(monkeypatch):
    captured = {}

    def fake_get(url, params=None, timeout=20):
        captured.update(params or {})
        return _Response([])

    monkeypatch.setattr(data_api, "_get", fake_get)
    data_api.get_leaderboard(user="0x" + "1" * 40)

    assert captured["user"] == "0x" + "1" * 40


def test_request_delay_has_a_polite_floor():
    original = data_api._limiter.min_delay
    try:
        data_api.set_request_delay(0.1)
        assert data_api._limiter.min_delay == 0.1
        with __import__("pytest").raises(ValueError):
            data_api.set_request_delay(0.05)
    finally:
        data_api._limiter.min_delay = original


def test_get_retries_transient_http_408(monkeypatch):
    responses = [
        _HTTPResponse(408, {"error": "timeout"}),
        _HTTPResponse(200, [{"ok": True}]),
    ]
    monkeypatch.setattr(data_api._limiter, "wait", lambda: None)
    monkeypatch.setattr(data_api._limiter, "backoff_delay", lambda attempt: 0)
    monkeypatch.setattr(data_api.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        data_api.requests,
        "get",
        lambda *args, **kwargs: responses.pop(0),
    )

    response = data_api._get("https://data-api.polymarket.com/trades")

    assert response.json() == [{"ok": True}]
    assert responses == []


def test_resume_reuses_only_complete_matching_oos_artifacts():
    artifact = {
        "schema_version": 2,
        "complete": True,
        "window": {
            "start_ts": 100,
            "end_ts": 200,
            "score_since_ts": 50,
        },
    }

    assert reusable_artifact(artifact, 100, 200, 50, 100000) is True
    incomplete = {
        **artifact,
        "complete": False,
        "selection_semantics": {"max_closed_positions": 100000},
    }
    assert reusable_artifact(incomplete, 100, 200, 50, 100000) is False
    assert reusable_artifact(
        incomplete,
        100,
        200,
        50,
        100000,
        reuse_incomplete=True,
    ) is True
    assert reusable_artifact(
        incomplete,
        100,
        200,
        50,
        200000,
        reuse_incomplete=True,
    ) is False
    assert reusable_artifact(artifact, 101, 200, 50, 100000) is False


def test_wallet_selection_supports_disjoint_chunks():
    wallets = [
        {"proxyWallet": f"0x{index:040x}"}
        for index in range(10)
    ]

    selected = select_wallets(wallets, None, wallet_offset=3, max_wallets=4)

    assert selected == wallets[3:7]


def test_reused_artifact_row_replaces_stale_error_and_rebuilds_counts():
    summary = {
        "n_pool_wallets": 3,
        "wallets": [
            {"wallet": "wallet-a", "error": "timeout"},
            {
                "wallet": "wallet-b",
                "artifact": "wallet-b.json.gz",
                "complete": True,
                "n_trades": 2,
                "n_closed_positions": 3,
            },
        ]
    }
    replace_summary_row(summary, {
        "wallet": "wallet-a",
        "artifact": "wallet-a.json.gz",
        "complete": False,
        "n_trades": 5,
        "n_closed_positions": 7,
    })

    refresh_summary_counts(summary)

    assert summary["n_completed"] == 2
    assert summary["n_complete"] == 1
    assert summary["n_incomplete"] == 1
    assert summary["n_failed"] == 0
    assert summary["total_trades"] == 7
    assert summary["total_closed_positions"] == 10
    assert summary["n_pool_rows"] == 2
    assert summary["n_pool_missing"] == 1
    assert selection_has_problems(summary, {"wallet-a", "wallet-b"}) is True
    assert selection_has_problems(summary, {"wallet-b"}) is False


def test_old_cap_artifact_is_complete_when_saved_tails_overlap():
    artifact = {
        "complete": False,
        "trade_collection": {"complete": True},
        "closed_position_collection": {
            "directions": {
                "DESC": {"natural_end": False},
                "ASC": {"natural_end": False},
            },
            "direction_overlap_rows": 21707,
            "hit_max_positions": True,
            "complete_lifetime_range": False,
            "missing_middle_history": True,
        },
    }

    changed = reconcile_artifact_completeness(artifact)

    assert changed is True
    assert artifact["complete"] is True
    assert artifact["closed_position_collection"]["complete_lifetime_range"] is True
    assert artifact["closed_position_collection"]["missing_middle_history"] is False


def test_artifact_summary_row_preserves_compact_coverage_diagnostics(tmp_path):
    artifact = {
        "complete": False,
        "trades": [{"id": 1}],
        "closed_positions": [{"id": 2}, {"id": 3}],
        "trade_collection": {
            "requests_made": 5,
            "retryable_error_splits": [{"start": 1}],
            "saturated_leaves": [],
            "failed_leaves": [{"start": 2}],
        },
        "closed_position_collection": {
            "requests_made": 7,
            "direction_overlap_rows": 3,
            "hit_max_positions": True,
        },
        "elapsed_seconds": 4.5,
    }

    row = artifact_summary_row("wallet-a", artifact, tmp_path / "wallet.json.gz")

    assert row["n_trades"] == 1
    assert row["n_closed_positions"] == 2
    assert row["trade_timeout_splits"] == 1
    assert row["trade_failed_leaves"] == 1
    assert row["closed_position_overlap_rows"] == 3
    assert row["closed_position_hit_max"] is True


def test_collect_wallet_reuses_complete_trade_component(monkeypatch):
    existing = {
        "schema_version": 2,
        "window": {"start_ts": 100, "end_ts": 200, "score_since_ts": 50},
        "trades": [{"conditionId": "trade-a"}],
        "trade_collection": {"complete": True, "requests_made": 9},
        "closed_positions": [],
        "closed_position_collection": {"complete_lifetime_range": False},
    }
    monkeypatch.setattr(
        "analysis.collectors.oos_trade_tape_v2.get_all_trades_in_window",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("trade refetch")),
    )
    monkeypatch.setattr(
        "analysis.collectors.oos_trade_tape_v2.get_all_closed_positions_with_metadata",
        lambda *args, **kwargs: (
            [{"conditionId": "closed-a"}],
            {"complete_lifetime_range": True, "requests_made": 2},
        ),
    )

    artifact = collect_wallet(
        {"proxyWallet": "0x" + "1" * 40},
        start_ts=100,
        end_ts=200,
        score_since_ts=50,
        max_closed_positions=200000,
        existing_artifact=existing,
    )

    assert artifact["trades"] == existing["trades"]
    assert artifact["closed_positions"] == [{"conditionId": "closed-a"}]
    assert artifact["reused_components"] == {
        "trades": True,
        "closed_positions": False,
    }
    assert artifact["complete"] is True


def test_collector_main_starts_new_run_without_existing_artifact(
    monkeypatch,
    tmp_path,
):
    wallet = "0x" + "1" * 40
    locked_pool = tmp_path / "locked_pool.json"
    locked_pool.write_text(
        '{"wallets":[{"proxyWallet":"' + wallet + '"}]}',
        encoding="utf-8",
    )
    out_root = tmp_path / "runs"
    monkeypatch.setattr(oos_collector, "DEFAULT_METRICS", tmp_path / "metrics")

    def fake_collect(
        wallet_entry,
        start_ts,
        end_ts,
        score_since_ts,
        max_closed_positions,
        existing_artifact=None,
    ):
        assert existing_artifact is None
        return {
            "schema_version": 2,
            "wallet": wallet_entry["proxyWallet"],
            "window": {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "score_since_ts": score_since_ts,
            },
            "trades": [],
            "closed_positions": [],
            "trade_collection": {"complete": True, "requests_made": 1},
            "closed_position_collection": {
                "complete_lifetime_range": True,
                "requests_made": 1,
            },
            "complete": True,
            "elapsed_seconds": 0.01,
        }

    monkeypatch.setattr(oos_collector, "collect_wallet", fake_collect)
    monkeypatch.setattr(
        "sys.argv",
        [
            "oos_trade_tape_v2.py",
            "--start",
            "2026-05-23",
            "--end",
            "2026-07-21",
            "--locked-pool",
            str(locked_pool),
            "--out-root",
            str(out_root),
        ],
    )

    assert oos_collector.main() == 0
    summary = (
        out_root / "2026-05-23_to_2026-07-21" / "summary.json"
    )
    payload = __import__("json").loads(summary.read_text(encoding="utf-8"))
    assert payload["n_completed"] == 1
    assert payload["n_failed"] == 0


def test_collector_main_runs_wallet_workers_concurrently(
    monkeypatch,
    tmp_path,
):
    wallets = ["0x" + f"{index:040x}" for index in (1, 2)]
    locked_pool = tmp_path / "locked_pool.json"
    locked_pool.write_text(
        __import__("json").dumps({
            "wallets": [{"proxyWallet": wallet} for wallet in wallets]
        }),
        encoding="utf-8",
    )
    out_root = tmp_path / "runs"
    monkeypatch.setattr(oos_collector, "DEFAULT_METRICS", tmp_path / "metrics")
    barrier = threading.Barrier(2)

    def fake_collect(
        wallet_entry,
        start_ts,
        end_ts,
        score_since_ts,
        max_closed_positions,
        existing_artifact=None,
    ):
        barrier.wait(timeout=2)
        return {
            "schema_version": 2,
            "wallet": wallet_entry["proxyWallet"],
            "window": {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "score_since_ts": score_since_ts,
            },
            "trades": [],
            "closed_positions": [],
            "trade_collection": {"complete": True, "requests_made": 1},
            "closed_position_collection": {
                "complete_lifetime_range": True,
                "requests_made": 1,
            },
            "complete": True,
            "elapsed_seconds": 0.01,
        }

    monkeypatch.setattr(oos_collector, "collect_wallet", fake_collect)
    monkeypatch.setattr(
        "sys.argv",
        [
            "oos_trade_tape_v2.py",
            "--start",
            "2026-05-23",
            "--end",
            "2026-07-21",
            "--locked-pool",
            str(locked_pool),
            "--out-root",
            str(out_root),
            "--workers",
            "2",
        ],
    )

    assert oos_collector.main() == 0
    summary = (
        out_root / "2026-05-23_to_2026-07-21" / "summary.json"
    )
    payload = __import__("json").loads(summary.read_text(encoding="utf-8"))
    assert payload["workers"] == 2
    assert payload["n_completed"] == 2
    assert payload["n_complete"] == 2
    assert payload["n_failed"] == 0


def test_streaming_closed_repair_preserves_trades(tmp_path):
    import gzip
    import json

    path = tmp_path / "wallet.json.gz"
    original = {
        "schema_version": 2,
        "wallet": "0x" + "1" * 40,
        "username": "tester",
        "window": {"start_ts": 100, "end_ts": 200, "score_since_ts": 50},
        "selection_semantics": {"max_closed_positions": 100000},
        "trades": [{"conditionId": "a"}, {"conditionId": "b"}],
        "closed_positions": [{"conditionId": "old"}],
        "trade_collection": {"complete": True, "requests_made": 3},
        "closed_position_collection": {"complete_lifetime_range": False},
        "complete": False,
        "elapsed_seconds": 1,
        "collected_at": "2026-07-11T00:00:00+00:00",
    }
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump(original, file)
    metadata = load_artifact_metadata_streaming(path)
    closed = [{"conditionId": "new-a"}, {"conditionId": "new-b"}]
    closed_meta = {
        "complete_lifetime_range": True,
        "requests_made": 4,
        "direction_overlap_rows": 1,
    }

    complete, n_trades = stream_rewrite_closed_positions(
        path,
        metadata,
        closed,
        closed_meta,
        max_closed_positions=200000,
        elapsed_seconds=2.5,
    )
    with gzip.open(path, "rt", encoding="utf-8") as file:
        repaired = json.load(file)

    assert complete is True
    assert n_trades == 2
    assert repaired["trades"] == original["trades"]
    assert repaired["closed_positions"] == closed
    assert repaired["selection_semantics"]["max_closed_positions"] == 200000
    assert repaired["reused_components"]["trades"] is True


def test_saturated_window_splits_and_returns_complete_ordered_rows(monkeypatch):
    calls = []

    def fake_get_trades(user, limit, offset, taker_only, side, start, end):
        calls.append((start, end))
        if (start, end) == (0, 9):
            return [_trade(9, 90), _trade(8, 80)]
        if (start, end) == (0, 4):
            return [_trade(4, 40)]
        if (start, end) == (5, 9):
            return [_trade(9, 90)]
        raise AssertionError((start, end))

    monkeypatch.setattr(data_api, "get_trades", fake_get_trades)
    rows, meta = data_api.get_all_trades_in_window(
        "0x" + "2" * 40,
        start=0,
        end=9,
        page_size=2,
    )

    assert calls == [(0, 9), (0, 4), (5, 9)]
    assert [row["timestamp"] for row in rows] == [4, 9]
    assert meta["complete"] is True
    assert meta["requests_made"] == 3


def test_persistent_408_window_splits_after_request_retries(monkeypatch):
    calls = []

    def fake_get_trades(user, limit, offset, taker_only, side, start, end):
        calls.append((start, end))
        if (start, end) == (0, 9):
            response = requests.Response()
            response.status_code = 408
            raise requests.exceptions.HTTPError(response=response)
        if (start, end) == (0, 4):
            return [_trade(4, 40)]
        if (start, end) == (5, 9):
            return [_trade(9, 90)]
        raise AssertionError((start, end))

    monkeypatch.setattr(data_api, "get_trades", fake_get_trades)
    rows, meta = data_api.get_all_trades_in_window(
        "0x" + "2" * 40,
        start=0,
        end=9,
        page_size=2,
    )

    assert calls == [(0, 9), (0, 4), (5, 9)]
    assert [row["timestamp"] for row in rows] == [4, 9]
    assert meta["complete"] is True
    assert meta["retryable_error_splits"] == [
        {"start": 0, "end": 9, "status_code": 408}
    ]


def test_persistent_408_one_second_leaf_is_retained_as_incomplete(monkeypatch):
    def fake_get_trades(*args, **kwargs):
        response = requests.Response()
        response.status_code = 408
        raise requests.exceptions.HTTPError(response=response)

    monkeypatch.setattr(data_api, "get_trades", fake_get_trades)

    rows, meta = data_api.get_all_trades_in_window(
        "0x" + "2" * 40,
        start=100,
        end=100,
        page_size=2,
    )

    assert rows == []
    assert meta["complete"] is False
    assert meta["failed_leaves"] == [{
        "start": 100,
        "end": 100,
        "status_code": 408,
        "error": "HTTPError",
    }]


def test_deduplicates_rows_returned_across_leaf_windows(monkeypatch):
    duplicate = _trade(5, 50)

    def fake_get_trades(user, limit, offset, taker_only, side, start, end):
        if (start, end) == (0, 10):
            return [_trade(10, 100), _trade(9, 90), _trade(8, 80)]
        if (start, end) == (0, 5):
            return [_trade(1, 10), duplicate]
        if (start, end) == (6, 10):
            return [duplicate]
        raise AssertionError((start, end))

    monkeypatch.setattr(data_api, "get_trades", fake_get_trades)
    rows, meta = data_api.get_all_trades_in_window(
        "0x" + "3" * 40,
        start=0,
        end=10,
        page_size=3,
    )

    assert [row["timestamp"] for row in rows] == [1, 5]
    assert meta["n_duplicates_removed"] == 1


def test_marks_one_second_saturation_incomplete(monkeypatch):
    monkeypatch.setattr(
        data_api,
        "get_trades",
        lambda *args, **kwargs: [_trade(100, 1), _trade(100, 2)],
    )
    rows, meta = data_api.get_all_trades_in_window(
        "0x" + "4" * 40,
        start=100,
        end=100,
        page_size=2,
    )

    assert len(rows) == 2
    assert meta["complete"] is False
    assert meta["saturated_leaves"] == [{"start": 100, "end": 100, "n": 2}]


def test_closed_positions_stop_after_crossing_cutoff(monkeypatch):
    calls = []

    def fake_closed(user, limit, offset, sort_by, sort_direction):
        calls.append(offset)
        if offset == 0:
            return [
                {"conditionId": "new", "asset": "1", "outcome": "Yes", "timestamp": 200},
                {"conditionId": "mid", "asset": "2", "outcome": "Yes", "timestamp": 150},
            ]
        if offset == 2:
            return [
                {"conditionId": "edge", "asset": "3", "outcome": "Yes", "timestamp": 100},
                {"conditionId": "old", "asset": "4", "outcome": "Yes", "timestamp": 99},
            ]
        raise AssertionError(offset)

    monkeypatch.setattr(data_api, "get_closed_positions", fake_closed)
    rows, meta = data_api.get_closed_positions_since(
        "0x" + "5" * 40,
        since_ts=100,
        through_ts=175,
        page_size=2,
    )

    assert calls == [0, 2]
    assert [row["conditionId"] for row in rows] == ["edge", "mid"]
    assert meta["reached_cutoff"] is True
    assert meta["stop_reason"] == "crossed_cutoff"
    assert meta["complete_for_requested_range"] is True


def test_closed_positions_short_page_is_complete(monkeypatch):
    monkeypatch.setattr(
        data_api,
        "get_closed_positions",
        lambda *args, **kwargs: [
            {"conditionId": "one", "asset": "1", "outcome": "Yes", "timestamp": 120}
        ],
    )
    rows, meta = data_api.get_closed_positions_since(
        "0x" + "6" * 40,
        since_ts=100,
        page_size=2,
    )

    assert len(rows) == 1
    assert meta["stop_reason"] == "short_page"
    assert meta["complete_for_requested_range"] is True


def test_lifetime_closed_positions_are_complete_when_direction_tails_overlap(monkeypatch):
    rows = {index: _position(index, index) for index in range(1, 7)}

    def fake_closed(user, limit, offset, sort_by, sort_direction):
        pages = {
            ("DESC", 0): [rows[6], rows[5]],
            ("DESC", 2): [rows[4], rows[3]],
            ("DESC", 4): [rows[4], rows[3]],
            ("DESC", 6): [rows[4], rows[3]],
            ("ASC", 0): [rows[1], rows[2]],
            ("ASC", 2): [rows[3], rows[4]],
            ("ASC", 4): [rows[3], rows[4]],
        }
        return pages[(sort_direction, offset)]

    monkeypatch.setattr(data_api, "get_closed_positions", fake_closed)
    positions, meta = data_api.get_all_closed_positions_with_metadata(
        "0x" + "6" * 40,
        page_size=2,
    )

    assert [row["timestamp"] for row in positions] == [1, 2, 3, 4, 5, 6]
    assert meta["direction_overlap_rows"] == 2
    assert meta["directions"]["ASC"]["stop_reason"] == "direction_overlap"
    assert meta["complete_lifetime_range"] is True
    assert meta["missing_middle_history"] is False


def test_direction_overlap_stops_before_safety_cap(monkeypatch):
    rows = {index: _position(index, index) for index in range(1, 7)}

    def fake_closed(user, limit, offset, sort_by, sort_direction):
        pages = {
            ("DESC", 0): [rows[6], rows[5]],
            ("DESC", 2): [rows[4], rows[3]],
            ("DESC", 4): [rows[4], rows[3]],
            ("DESC", 6): [rows[4], rows[3]],
            ("ASC", 0): [rows[1], rows[2]],
            ("ASC", 2): [rows[3], rows[4]],
        }
        return pages[(sort_direction, offset)]

    monkeypatch.setattr(data_api, "get_closed_positions", fake_closed)
    positions, meta = data_api.get_all_closed_positions_with_metadata(
        "0x" + "9" * 40,
        page_size=2,
        max_positions=7,
    )

    assert len(positions) == 6
    assert meta["hit_max_positions"] is False
    assert meta["direction_overlap_rows"] == 2
    assert meta["complete_lifetime_range"] is True
    assert meta["missing_middle_history"] is False


def test_lifetime_closed_positions_flag_disjoint_unreachable_middle(monkeypatch):
    rows = {index: _position(index, index) for index in (1, 2, 9, 10)}

    def fake_closed(user, limit, offset, sort_by, sort_direction):
        if sort_direction == "DESC":
            return [rows[10], rows[9]]
        return [rows[1], rows[2]]

    monkeypatch.setattr(data_api, "get_closed_positions", fake_closed)
    positions, meta = data_api.get_all_closed_positions_with_metadata(
        "0x" + "7" * 40,
        page_size=2,
    )

    assert [row["timestamp"] for row in positions] == [1, 2, 9, 10]
    assert meta["direction_overlap_rows"] == 0
    assert meta["complete_lifetime_range"] is False
    assert meta["missing_middle_history"] is True


def test_empty_page_after_full_page_does_not_claim_natural_end(monkeypatch):
    rows = {index: _position(index, index) for index in (1, 2, 9, 10)}

    def fake_closed(user, limit, offset, sort_by, sort_direction):
        if offset > 0:
            return []
        if sort_direction == "DESC":
            return [rows[10], rows[9]]
        return [rows[1], rows[2]]

    monkeypatch.setattr(data_api, "get_closed_positions", fake_closed)
    _, meta = data_api.get_all_closed_positions_with_metadata(
        "0x" + "8" * 40,
        page_size=2,
    )

    assert meta["directions"]["DESC"]["stop_reason"] == "empty_after_full_page"
    assert meta["directions"]["ASC"]["stop_reason"] == "empty_after_full_page"
    assert meta["complete_lifetime_range"] is False