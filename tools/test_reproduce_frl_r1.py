"""Unit tests of the FRL revision runner on synthetic inputs (no data download needed)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import reproduce_frl_r1 as runner  # noqa: E402
from frl_r1_replay import leader_addresses  # noqa: E402
from reproduce_copy_trading import InputContractError, sha256  # noqa: E402


def test_compare_counts_missing_values_and_list_lengths_as_failures():
    reference = {"a": 1, "b": [1, 2], "c": {"d": "x"}}
    assert runner.compare(reference, {"a": 1, "b": [1, 2], "c": {"d": "x"}, "e": 5})["failures"] == []
    missing = runner.compare(reference, {"a": 1, "b": [1, 2], "c": {}})
    assert [f["pointer"] for f in missing["failures"]] == ["/c/d"]
    shorter = runner.compare({"b": [1, 2]}, {"b": [1]})
    assert {f["pointer"] for f in shorter["failures"]} == {"/b/#len", "/b/1"}


def test_compare_types_and_tolerance():
    assert runner.compare({"x": 1}, {"x": 1.0})["failures"] == []
    assert runner.compare({"x": True}, {"x": 1})["failures"]
    assert runner.compare({"x": 0.123456789012}, {"x": 0.123456789013})["failures"] == []
    assert runner.compare({"x": 0.123456789012}, {"x": 0.1234568})["failures"]
    assert runner.compare({"x": 0.5}, {"x": 0.5000009})["failures"] == []  # six-place value
    assert runner.compare({"x": "a"}, {"x": "b"})["failures"]
    assert runner.compare({"x": None}, {"x": 0})["failures"]


def test_compare_ignores_wildcard_patterns_and_their_children():
    reference = {"arms": {"h": {"base": {"case_id": "a", "n": 1}}}, "build": {"k": 1}}
    recomputed = {"arms": {"h": {"base": {"case_id": "b", "n": 1}}}}
    result = runner.compare(reference, recomputed, ["/arms/*/*/case_id", "/build"])
    assert result["failures"] == [] and result["checked_values"] == 1


def write_gz(path: Path, value) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(value, handle)
    return path


def test_leader_addresses_join_and_its_consistency_checks(tmp_path):
    def row(alias, address, ts):
        return {"conditionId": "0xc", "outcome_side": "Yes", "trade_ts": ts, "entry_ts": ts + 3600,
                "leader_wallet": alias if address is None else address}

    ledger = write_gz(tmp_path / "ledger.json.gz", {"trades": [row("wallet-a", None, 1), row("wallet-b", None, 2)]})
    v1 = tmp_path / "v1.json"
    v1.write_text(json.dumps({"rows": [row(None, "0xaa", 1), row(None, "0xbb", 2)]}), encoding="utf-8")
    assert leader_addresses(ledger, v1) == {"wallet-a": "0xaa", "wallet-b": "0xbb"}
    v1.write_text(json.dumps({"rows": [row(None, "0xaa", 1), row(None, "0xaa", 2)]}), encoding="utf-8")
    with pytest.raises(InputContractError, match="one address"):
        leader_addresses(ledger, v1)
    v1.write_text(json.dumps({"rows": [row(None, "0xaa", 1)]}), encoding="utf-8")
    with pytest.raises(InputContractError, match="no frl-v1 follow fact"):
        leader_addresses(ledger, v1)


def test_step_order_adds_prerequisites_once():
    contract = json.loads(runner.CONTRACT_PATH.read_text(encoding="utf-8"))
    assert runner.step_order(["entry_timing", "book_summary"], contract) == [
        "book_records", "entry_timing", "book_summary"]
    with pytest.raises(InputContractError):
        runner.step_order(["no_such_step"], contract)


def test_undeclared_file_in_an_input_folder_is_rejected(tmp_path, monkeypatch):
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps({
        "schema_version": 1, "bundle_format": "test", "manifest": "input_manifest.json", "scope": "test",
        "reference_dir": "ref", "ignored_fields": [], "components": {"inputs": {"required_roles": []}},
        "steps": {}}), encoding="utf-8")
    root = tmp_path / "bundle"
    (root / "inputs").mkdir(parents=True)
    declared = root / "inputs" / "a.json"
    declared.write_text("{}", encoding="utf-8")
    (root / "input_manifest.json").write_text(json.dumps({
        "schema_version": 1, "bundle_format": "test", "contract_sha256": sha256(contract_path),
        "available_components": ["inputs"],
        "files": [{"path": "inputs/a.json", "bytes": declared.stat().st_size, "sha256": sha256(declared)}]}),
        encoding="utf-8")
    monkeypatch.setattr(runner, "CONTRACT_PATH", contract_path)
    run = runner.Run(root, None, tmp_path / "out")
    run.check_folders(["inputs"])
    (root / "inputs" / "extra.json").write_text("{}", encoding="utf-8")
    with pytest.raises(InputContractError, match="undeclared file"):
        run.check_folders(["inputs"])


def test_results_index_matches_the_reference_outputs_and_catches_a_wrong_value(monkeypatch):
    import frl_r1_results_index as index
    assert index.check() == []
    original = index.entries

    def broken():
        rows = original()
        rows[0] = {**rows[0], "shown": "999.9"}
        return rows
    monkeypatch.setattr(index, "entries", broken)
    assert any("999.9" in failure for failure in index.check())


def test_write_replaces_only_its_own_section_and_never_another_file(tmp_path):
    import frl_r1_results_index as index
    target = tmp_path / "RESULTS_INDEX.md"
    part_1 = "# Results Index\n\n- [Part 2](#part-2)\n\n## Part 1\n\nkept\n\n"
    target.write_text(f"{part_1}{index.HEADING}\n\nold rows\n", encoding="utf-8")
    index.write_section(target, index.HEADING, f"{index.HEADING}\n\nnew rows\n")
    assert target.read_text(encoding="utf-8") == f"{part_1}{index.HEADING}\n\nnew rows\n"
    other = tmp_path / "README.md"
    other.write_text("no such section\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        index.write_section(other, index.HEADING, "x\n")
    assert other.read_text(encoding="utf-8") == "no such section\n"


def test_the_guides_keep_every_table_row_whole_and_name_only_article_sections():
    import frl_r1_data_dictionary as dictionary
    import frl_r1_results_index as index

    def cell_counts(text):
        tables, rows = [], []
        for line in [*text.splitlines(), ""]:
            if line.startswith("|"):
                rows.append(len(re.split(r"(?<!\\)\|", line.strip()[1:-1])))
            elif rows:
                tables, rows = [*tables, rows], []
        return tables

    archive_2 = dictionary.render(None)
    for text in (index.render(), archive_2):
        assert all(len(set(rows)) == 1 for rows in cell_counts(text))
    assert "Section 2.10" not in archive_2 and "Section 3.2" not in archive_2
