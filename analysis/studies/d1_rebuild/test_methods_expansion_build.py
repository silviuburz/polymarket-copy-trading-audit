from __future__ import annotations

import gzip
import json
import sqlite3
import threading

import pytest

from analysis.studies.d1_rebuild.methods_expansion_build import (
    CachedPolygon, PolygonResolutionClient, build_economics, match_key, source_path,
    partition_condition_ids,
    extension_block_window, BASELINE_END,
    build_event_index, CTF_ADDRESS, CONDITION_RESOLUTION_TOPIC,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import root_array
from analysis.studies.d1_rebuild.methods_expansion_collect import (
    START, END, collect_one, write_capture,
)
from analysis.studies.d1_rebuild.methods_expansion_common import sha256_file, canonical_hash, atomic_json
from analysis.studies.d1_rebuild.methods_expansion_corpus import ready_capture


def test_score_identity_tolerates_only_float_roundoff():
    assert match_key(100, 0.1964351041, 1, .2) == match_key(100, 0.19643510409999998, 1, .2)
    assert match_key(100, .19, 1, .2) != match_key(100, .20, 1, .2)


def test_economic_companion_keeps_share_denominator_and_cost_proxy_distinct(tmp_path):
    data = tmp_path / "analysis/data"
    data.mkdir(parents=True)
    raw = data / "raw.json.gz"
    with gzip.open(raw, "wt", encoding="utf-8") as handle:
        json.dump({"closed_positions": [{
            "conditionId": "condition", "asset": "123", "outcome": "Yes", "outcomeIndex": 0,
            "avgPrice": .4, "realizedPnl": 60, "totalBought": 100,
        }]}, handle)
    with sqlite3.connect(data / "oos_event_store_60d_v1.sqlite") as db:
        db.executescript("""
            CREATE TABLE source_wallets(wallet_id INTEGER,artifact TEXT,complete INTEGER,wallet TEXT);
            CREATE TABLE resolution_events(resolution_id INTEGER,wallet_id INTEGER,resolution_ts INTEGER,
                                           brier REAL,won REAL,return_per_dollar REAL);
        """)
        db.execute("INSERT INTO source_wallets VALUES (1,?,1,'wallet')", (str(raw),))
        db.execute("INSERT INTO resolution_events VALUES (1,1,100,?,1,.6)", ((.4 - 1) ** 2,))
    with sqlite3.connect(data / "condition_resolution_map_v2.sqlite") as db:
        db.executescript("""CREATE TABLE condition_records(condition_id TEXT,usable INTEGER,resolution_ts INTEGER,
            clock_source TEXT,outcomes_json TEXT,outcomes_by_index_json TEXT);""")
        db.execute("INSERT INTO condition_records VALUES ('condition',1,100,'chain',?,?)",
                   (json.dumps({"Yes": 1, "No": 0}), "[1,0]"))
    output = tmp_path / "companion.sqlite"
    result = build_economics(tmp_path, "prospective", output)
    assert result["rows"] == 1
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT pnl_usdc,shares,purchase_cost_proxy FROM score_economics").fetchone() == (60, 100, 40)


def test_windows_source_prefix_is_contained_in_supplied_data_root(tmp_path):
    path = tmp_path / "analysis/data/raw.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    assert source_path(tmp_path, r"C:\old\analysis\data\raw.json") == path


def test_large_captured_arrays_are_read_without_loading_the_wallet(tmp_path):
    path = tmp_path / "wallet.json.gz"
    trades = [{"index": n, "text": "a" * 100} for n in range(1200)]
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump({"requests": 123456789, "trades": trades, "positions": [{"asset": "123"}]}, handle)
    assert sum(row["index"] for row in root_array(path, "trades")) == sum(range(1200))
    assert list(root_array(path, "positions")) == [{"asset": "123"}]


def test_block_queries_are_cached_independently_of_batch_order(tmp_path, monkeypatch):
    calls = []

    def post(self, payload, rpc_url=None):
        if isinstance(payload, list):
            return [post(self, item, rpc_url) for item in payload]
        number = payload["params"][0]
        calls.append(number)
        return {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"timestamp": "0x64", "number": number, "hash": "0xblock"}}

    monkeypatch.setattr(PolygonResolutionClient, "_post", post)
    client = CachedPolygon.__new__(CachedPolygon)
    client.cache, client.rpc_url, client.fallback_rpc_urls = tmp_path, "primary", ()
    client.cache_lock, client.block_hashes = threading.Lock(), {}
    client.batch_gate = type("Gate", (), {"wait": lambda self: None})()
    assert client.get_block_timestamps([100, 200]) == {100: 100, 200: 100}
    assert client.get_block_timestamps([200, 100]) == {100: 100, 200: 100}
    assert calls == ["0x64", "0xc8"]


def resolution_event():
    return {
        "topics": [CONDITION_RESOLUTION_TOPIC, "0x" + "ab" * 32,
                   "0x" + "0" * 64, "0x" + "1" * 64],
        "data": "0x" + "".join(f"{word:064x}" for word in (2, 64, 2, 1, 0)),
        "blockNumber": "0x64", "blockHash": "0x" + "2" * 64,
        "transactionHash": "0x" + "3" * 64, "logIndex": "0x0",
    }


def test_common_clock_rejects_a_header_from_a_different_block_hash():
    client = CachedPolygon.__new__(CachedPolygon)
    client.block_hashes = {100: "0xdifferent"}
    client.get_resolution_logs = lambda *args: [resolution_event()]
    client.get_block_timestamps = lambda *args: {100: 100}
    with pytest.raises(ValueError, match="different block hashes"):
        client.get_resolutions(["condition"])


def test_native_rpc_log_timestamp_does_not_require_another_header_request(tmp_path):
    event = {**resolution_event(), "blockTimestamp": "0x65"}
    client = CachedPolygon.__new__(CachedPolygon)
    client.cache, client.rpc_url, client.native_clocks = tmp_path, "primary", {}
    client.get_resolution_logs = lambda *args: [event]
    client.get_block_timestamps = lambda *args: pytest.fail("native chain timestamp must be reused")
    result = client.get_resolutions(["0x" + "ab" * 32])
    assert result["0x" + "ab" * 32]["block_timestamp"] == 101
    assert result["0x" + "ab" * 32]["timestamp_source"] == "native_polygon_rpc_log_blockTimestamp"


def test_non_bytes32_condition_is_excluded_without_padding_or_guessing():
    valid_id, short_id = "0x" + "ab" * 32, "0x" + "ab" * 30
    valid, excluded = partition_condition_ids([valid_id, short_id])
    assert valid == [valid_id]
    assert excluded[short_id]["condition_id"] == short_id
    assert excluded[short_id]["usable_for_simulation"] is False
    assert excluded[short_id]["resolution_ts"] is None


def test_capture_resume_uses_metadata_and_preserves_known_bytes(tmp_path, monkeypatch):
    directory = tmp_path / "raw_v2/fixture"
    directory.mkdir(parents=True)
    path = directory / "wallet.json.gz"
    payload = {
        "wallet": "wallet", "window": [START, END], "complete": True,
        "elapsed_seconds": 2.0, "requests": 3,
        "trade_collection": {"rows": 2}, "position_collection": {"unique_positions": 1},
        "trades": [{"event": 1}, {"event": 2}], "positions": [{"asset": "123"}],
    }
    write_capture(path, payload)
    digest = sha256_file(path)
    monkeypatch.setattr("analysis.studies.d1_rebuild.methods_expansion_collect.DataAPIv2",
                        lambda **kwargs: pytest.fail("completed captures must not call the API"))
    result = collect_one("wallet", tmp_path, "fixture", digest)
    assert result["reused"] and result["trades"] == 2 and result["positions"] == 1
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        assert json.load(handle) == payload
    with pytest.raises(ValueError, match="bytes changed"):
        collect_one("wallet", tmp_path, "fixture", "0" * 64)
    assert sha256_file(path) == digest


def test_extension_block_window_includes_the_exact_start_second(tmp_path):
    class Blocks:
        cache = tmp_path
        head = (BASELINE_END + 1) // 2 + 2

        def _post(self, payload):
            number = int(payload["params"][0], 16)
            return {"result": {"timestamp": hex(number * 2)}}

    result = extension_block_window(Blocks())
    assert result["first_block_ts"] == BASELINE_END + 1
    assert result["preceding_block_ts"] < BASELINE_END + 1


def test_event_census_covers_the_last_pending_ranges_and_resumes_without_network(tmp_path, monkeypatch):
    class Events:
        cache, rpc_url, head = tmp_path, "primary", 40004

        def _post(self, payload):
            low, high = (int(payload["params"][0][key], 16) for key in ("fromBlock", "toBlock"))
            events = [{
                "address": CTF_ADDRESS, "blockNumber": hex(number),
                "blockHash": "0x" + f"{number + 1000:064x}",
                "transactionHash": "0x" + f"{number + 2000:064x}", "logIndex": "0x0",
                "topics": [CONDITION_RESOLUTION_TOPIC, "0x" + f"{number:064x}",
                           "0x" + "0" * 64, "0x" + "1" * 64],
            } for number in (1, 20001, 40001) if low <= number <= high]
            body = {"result": events}
            key = canonical_hash({"url": self.rpc_url, "payload": payload})
            atomic_json(self.cache / f"{key}.json", {"request": payload, "response": body})
            return body

    client = Events()
    monkeypatch.setattr("analysis.studies.d1_rebuild.methods_expansion_build.require_disk", lambda *args: None)
    window = {"from_block": 0, "head_block": client.head}
    path = build_event_index(client, window)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM ranges").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
    monkeypatch.setattr(client, "_post", lambda *args: pytest.fail("completed event census must be reused"))
    assert build_event_index(client, window) == path


def test_capture_readiness_accepts_only_explicit_accounted_entity_exclusions(tmp_path):
    capture = {"status": "incomplete", "completed_wallets": 1052, "requested_wallets": 1054,
               "records": [{"wallet": f"wallet{index}"} for index in range(1052)],
               "failures": [{"wallet": "protocol-a"}, {"wallet": "protocol-b"}]}
    path = tmp_path / "COLLECTION_extension_final.json"
    atomic_json(path, capture)
    atomic_json(tmp_path / "ENTITY_EXCLUSIONS.json", {
        "capture_manifest_sha256": sha256_file(path),
        "excluded_wallets": {"protocol-a": {}, "protocol-b": {}},
    })
    assert ready_capture(tmp_path)["completed_wallets"] == 1052
    capture["failures"].append({"wallet": "unaccounted-failure"})
    atomic_json(path, capture)
    with pytest.raises(ValueError):
        ready_capture(tmp_path)
