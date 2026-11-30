from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from analysis.studies.d1_rebuild.condition_legacy_exclusion_audit import (
    classify_row,
    run_audit,
)


def test_classify_row_uses_frozen_fields() -> None:
    assert classify_row(None, "[]") == "missing common condition-resolution timestamp"
    assert classify_row(100, "[]") == "missing one-hot binary outcome vector"
    assert classify_row(100, "[1.0,0.0]") == "missing unambiguous outcome labels by index"


def test_audit_accounts_for_named_and_legacy_rows(tmp_path: Path) -> None:
    database = tmp_path / "conditions.sqlite"
    output = tmp_path / "audit.json"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            """
            CREATE TABLE condition_records(
                usable INTEGER NOT NULL,
                resolution_ts INTEGER,
                outcomes_by_index_json TEXT NOT NULL,
                exclusion_reason TEXT
            )
            """
        )
        connection.executemany(
            "INSERT INTO condition_records VALUES (?,?,?,?)",
            [
                (1, 100, "[1.0,0.0]", None),
                (0, None, "[]", "missing common condition-resolution timestamp"),
                (0, None, "[]", None),
                (0, 100, "[]", None),
                (0, 100, "[1.0,0.0]", None),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    result = run_audit(database, output)

    assert result["integrity_check"] == "ok"
    assert result["records"] == 5
    assert result["usable_records"] == 1
    assert result["unusable_records"] == 4
    assert result["legacy_null_reason_records"] == 3
    assert result["accounting_complete"] is True
    assert result["eligibility_changed"] is False
    assert json.loads(output.read_text())["combined_exclusion_accounting"] == {
        "missing common condition-resolution timestamp": 2,
        "missing one-hot binary outcome vector": 1,
        "missing unambiguous outcome labels by index": 1,
    }