from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def figures(tmp_path, monkeypatch):
    source = (Path(__file__).resolve().parents[1]
              / "docs/research/paper_copy_trading/submission/figures/scripts/make_corrected_figures.py")
    spec = importlib.util.spec_from_file_location("paper_figure_test_module", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "checkout"
    metrics = tmp_path / "reproduced/analysis/metrics_v2"
    root.mkdir()
    metrics.mkdir(parents=True)
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "METRICS", metrics)
    return module


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def test_external_metric_inputs_have_portable_lineage(figures):
    path = figures.METRICS / "group/result.json"
    write(path, {"n": 3})
    assert figures.load(path) == {"n": 3}
    entry = figures.READ_INPUTS["analysis/metrics_v2/group/result.json"]
    assert entry["sha256"] == figures.sha256_file(path)


def test_embedded_author_path_uses_only_declared_metric_tree(figures, tmp_path):
    author_path = tmp_path / "author/analysis/metrics_v2/group/input.json"
    write(author_path, {"n": 99})
    supplied = figures.METRICS / "group/input.json"
    write(supplied, {"n": 3})
    assert figures.resolve_audit_source(str(author_path)) == supplied
    with pytest.raises(ValueError, match="escapes"):
        figures.resolve_audit_source(str(tmp_path / "outside.json"))
    with pytest.raises(ValueError, match="escapes"):
        figures.resolve_audit_source("analysis/metrics_v2/../../../outside.json")


def test_declared_results_do_not_disable_dependency_integrity(figures):
    inputs = {
        "historical_ledger": "historical/ledger.json",
        "oos_ledger": "prospective/ledger.json",
        "transfer_audit": "transfer.json",
    }
    sources = {}
    for key, relative in inputs.items():
        path = figures.METRICS / relative
        write(path, {"n": 3})
        sources[key] = "analysis/metrics_v2/" + relative
        sources[key + "_sha256"] = figures.sha256_file(path)
    report = {"sources": sources}
    write(figures.METRICS / "reviewer_revision_audit_20260726.json", report)
    assert figures.verified_reviewer_audit() == report
    assert len(figures.READ_INPUTS) == 4
    write(figures.METRICS / "transfer.json", {"n": 4})
    with pytest.raises(RuntimeError, match="stale"):
        figures.verified_reviewer_audit()
