from __future__ import annotations

import hashlib
import json

import pytest

from analysis.studies.d1_rebuild import candidate_clock_chain_audit as audit
from analysis.studies.d1_rebuild.candidate_clock_chain_audit import check_reference, rpc_reader


def reference():
    return {"conditionId": "0x" + "1" * 64, "resolution_ts": 20,
            "reference_payouts": [1.0, 0.0], "sequence": 1, "group": "agreement"}


def test_missing_reference_remains_unclassified():
    row = reference()
    row["resolution_ts"] = None
    assert check_reference(row, lambda *args: pytest.fail("must not query missing reference"), 10)["status"] == "unclassified_missing_reference"


def test_unavailable_rpc_is_explicit_not_a_success():
    def unavailable(*args):
        raise RuntimeError("public source unavailable")
    result = check_reference(reference(), unavailable, 10)
    assert result["status"] == "unclassified_rpc"
    assert "unavailable" in result["error"]


def test_nonunique_resolution_log_is_not_a_success():
    def read(method, params):
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(10 + int(params[0], 16))}
        return []
    assert check_reference(reference(), read, 20)["status"] == "unclassified_resolution_log"


def test_offline_reader_never_falls_back_to_network(tmp_path):
    with pytest.raises(FileNotFoundError, match="offline"):
        rpc_reader(tmp_path, True)("eth_blockNumber", [])


def test_public_response_provenance_records_the_exact_archived_bytes(tmp_path):
    method, params = "eth_blockNumber", []
    identity = hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).hexdigest()
    path = tmp_path / f"{identity}.json"
    path.write_text(json.dumps({"result": "0x123"}), encoding="utf-8")
    records = {}
    assert rpc_reader(tmp_path, True, records)(method, params) == "0x123"
    assert records[identity]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert records[identity]["source_mode"] == "archived"


def test_repeat_lookup_does_not_erase_the_original_public_request_mode(tmp_path, monkeypatch):
    def fake_rpc(cache, method, params):
        identity = hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).hexdigest()
        path = cache / f"{identity}.json"
        if not path.exists():
            path.write_text(json.dumps({"result": "0x123"}), encoding="utf-8")
        return "0x123"
    monkeypatch.setattr(audit.chain, "rpc", fake_rpc)
    records = {}
    read = rpc_reader(tmp_path, False, records)
    read("eth_blockNumber", [])
    read("eth_blockNumber", [])
    assert next(iter(records.values()))["source_mode"] == "public_request"
