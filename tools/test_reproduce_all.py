"""Tests of reproduce_all.py on small synthetic files (no download, no replay)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import reproduce_all as ra  # noqa: E402


def test_a_damaged_archive_is_rejected_and_an_intact_one_accepted(tmp_path):
    path = tmp_path / "data.zip"
    path.write_bytes(b"frozen inputs")
    archive = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(b"frozen inputs").hexdigest()}
    assert ra.zip_is_valid(archive, path)
    path.write_bytes(b"frozen inpuTs")
    assert not ra.zip_is_valid(archive, path)


def test_extraction_refuses_a_path_outside_the_folder(tmp_path):
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    with zipfile.ZipFile(good, "w") as bundle:
        bundle.writestr("pkg/input_manifest.json", "{}")
    with zipfile.ZipFile(bad, "w") as bundle:
        bundle.writestr("../outside.txt", "x")
    data = tmp_path / "data"
    data.mkdir()
    assert (ra.extract({"folder": "pkg"}, good, data) / "input_manifest.json").is_file()
    with pytest.raises(ra.Failure, match="outside its folder"):
        ra.extract({"folder": "other"}, bad, data)
    assert not (tmp_path / "outside.txt").exists()


def test_a_zip_is_deleted_once_extracted_and_a_second_run_reuses_the_folder(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    path = data / "pkg.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("pkg/input_manifest.json", "{}")
    archive = {"part": 1, "file": "pkg.zip", "folder": "pkg", "bytes": path.stat().st_size,
               "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    folders = ra.prepare_data(tmp_path, [archive])
    assert (folders[1] / "input_manifest.json").is_file()
    assert not path.exists()
    assert ra.prepare_data(tmp_path, [archive]) == folders


def test_the_disk_check_states_the_space_needed(tmp_path, monkeypatch):
    monkeypatch.setattr(ra.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * ra.GIB))
    archive = {"folder": "pkg", "file": "pkg.zip", "bytes": ra.GIB}
    with pytest.raises(ra.Failure, match=r"10\.0 GiB free, about 20\.0 GiB needed") as error:
        ra.check_disk(tmp_path, [archive], venv_ready=True)
    assert any("--work-dir" in hint for hint in error.value.hints)


def test_a_finished_part_is_kept_and_an_unfinished_one_cleared(tmp_path):
    done, unfinished, foreign, logs = (tmp_path / name for name in ("part1", "part2", "mine", "logs"))
    for folder, complete in ((done, True), (unfinished, False)):
        folder.mkdir()
        (folder / "reproduction_report.json").write_text(json.dumps({"complete_reproduction": complete}))
        (folder / "reproduction.log").write_text("step log\n")
    assert ra.finished(done) and ra.finished(unfinished) is None
    ra.clear_unfinished(unfinished, logs)
    assert not unfinished.exists()
    assert [path.read_text() for path in logs.glob("part2_unfinished_*_reproduction.log")] == ["step log\n"]
    foreign.mkdir()
    with pytest.raises(ra.Failure, match="not a replay output"):
        ra.clear_unfinished(foreign, logs)
    assert foreign.exists()


def test_each_part_draws_the_article_figures_from_its_own_outputs(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ra, "run", lambda command, **kwargs: (calls.append([str(part) for part in command]), (0, []))[1])
    for part in (1, 2):
        ra.frl_figures(Path(sys.executable), tmp_path / f"part{part}", part)
    assert [call[call.index("--only") + 1:call.index("--metrics-dir")] for call in calls] == [["1", "3", "4"], ["2"]]
    assert [Path(call[call.index("--metrics-dir") + 1]) for call in calls] == [
        tmp_path / "part1" / "analysis" / "metrics_v2", tmp_path / "part2" / "analysis" / "metrics_v2"]


def test_a_finished_run_is_summarized_again_without_data_or_disk_space(tmp_path, monkeypatch):
    for part in ("part1", "part2"):
        (tmp_path / part).mkdir()
        (tmp_path / part / "reproduction_report.json").write_text(json.dumps({"complete_reproduction": True}))
    monkeypatch.setattr(ra.shutil, "disk_usage", lambda path: SimpleNamespace(free=ra.GIB))
    monkeypatch.setattr(ra, "ensure_environment", lambda python: Path(sys.executable))
    monkeypatch.setattr(ra, "quick_checks", lambda python, work: {"unit tests": {"passed": True, "details": "ok"}})
    monkeypatch.setattr(ra, "frl_figures", lambda python, out, part: "already rendered")
    monkeypatch.setattr(ra, "download", lambda *args: pytest.fail("a finished run must not download"))
    try:
        assert ra.main(["--work-dir", str(tmp_path)]) == 0
    finally:
        ra.LOG.file.close()
        ra.LOG.file = None
    assert "All checks passed." in (tmp_path / "SUMMARY.md").read_text(encoding="utf-8")
