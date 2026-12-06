from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

FIGURE_DIR = Path(__file__).resolve().parents[1] / "docs/research/paper_copy_trading/submission/figures"


@pytest.fixture
def frl_figures(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("frl_figure_test_module", FIGURE_DIR / "scripts/make_frl_figures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "OUT", tmp_path)
    module.base.READ_INPUTS.clear()
    return module


@pytest.mark.parametrize("number, paper_figure", [("3", "fig_methods_demonstration"),
                                                  ("4", "fig_protocol_diagnostics")])
def test_frl_figure_reads_the_same_hashed_inputs_as_the_paper_figure(frl_figures, tmp_path, number, paper_figure):
    frl_figures.FIGURES[number]()
    produced = json.loads((tmp_path / f"Figure_{number}.sources.json").read_text(encoding="utf-8"))
    reference = json.loads((FIGURE_DIR / f"{paper_figure}.sources.json").read_text(encoding="utf-8"))
    assert {(item["path"], item["sha256"]) for item in produced["inputs"]} == {
        (item["path"], item["sha256"]) for item in reference["inputs"]
    }
    assert (tmp_path / f"Figure_{number}.pdf").stat().st_size > 0


def test_order_book_figure_reads_only_the_order_book_summary(frl_figures, tmp_path):
    frl_figures.FIGURES["2"]()
    produced = json.loads((tmp_path / "Figure_2.sources.json").read_text(encoding="utf-8"))
    assert [item["path"] for item in produced["inputs"]] == [
        "analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json"]
    assert (tmp_path / "Figure_2.pdf").stat().st_size > 0


def test_order_book_figure_rejects_leader_groups_that_do_not_add_up(frl_figures, tmp_path, monkeypatch):
    summary = json.loads((frl_figures.base.METRICS / frl_figures.BOOK_SUMMARY).read_text(encoding="utf-8"))
    summary[frl_figures.BOOK_RULE]["status"]["G1"]["usable"] += 1
    metrics = tmp_path / "metrics"
    (metrics / frl_figures.BOOK_SUMMARY).parent.mkdir(parents=True)
    (metrics / frl_figures.BOOK_SUMMARY).write_text(json.dumps(summary), encoding="utf-8")
    monkeypatch.setattr(frl_figures.base, "METRICS", metrics)
    with pytest.raises(ValueError, match="do not add up"):
        frl_figures.book_check()
