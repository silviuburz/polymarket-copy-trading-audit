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


@pytest.mark.parametrize("number, paper_figure", [("2", "fig_methods_demonstration"),
                                                  ("3", "fig_protocol_diagnostics")])
def test_frl_figure_reads_the_same_hashed_inputs_as_the_paper_figure(frl_figures, tmp_path, number, paper_figure):
    frl_figures.FIGURES[number]()
    produced = json.loads((tmp_path / f"Figure_{number}.sources.json").read_text(encoding="utf-8"))
    reference = json.loads((FIGURE_DIR / f"{paper_figure}.sources.json").read_text(encoding="utf-8"))
    assert {(item["path"], item["sha256"]) for item in produced["inputs"]} == {
        (item["path"], item["sha256"]) for item in reference["inputs"]
    }
    assert (tmp_path / f"Figure_{number}.pdf").stat().st_size > 0
