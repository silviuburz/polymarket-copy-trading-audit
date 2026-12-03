from pathlib import Path

from analysis.collectors.historical_event_manifest import artifact_label


def test_artifact_label_accepts_workspace_relative_path():
    path = Path("analysis/data/traders_random/example.json.gz")

    assert artifact_label(path) == str(path)