from __future__ import annotations

import gzip
import json
import sqlite3
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from oos_raw_outcome_index_audit import (  # noqa: E402
    run_audit,
    sha256_file,
)


def test_raw_outcome_index_audit_matches_payout_vectors(tmp_path):
    wallet = "0x" + "1" * 40
    raw_path = tmp_path / "wallet.json.gz"
    with gzip.open(raw_path, "wt", encoding="utf-8") as file:
        json.dump({
            "trades": [
                {
                    "timestamp": 100,
                    "conditionId": "condition-a",
                    "outcome": "Yes",
                    "outcomeIndex": 0,
                },
                {
                    "timestamp": 200,
                    "conditionId": "condition-b",
                    "outcome": "No",
                    "outcomeIndex": 1,
                },
            ]
        }, file)
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "wallets": [{"wallet": wallet, "artifact": str(raw_path)}]
    }), encoding="utf-8")
    ledger_path = tmp_path / "ledger.json.gz"
    with gzip.open(ledger_path, "wt", encoding="utf-8") as file:
        json.dump({
            "trades": [
                {
                    "trade_ts": 100,
                    "leader_wallet": wallet,
                    "conditionId": "condition-a",
                    "outcome_side": "Yes",
                    "outcome": 1.0,
                },
                {
                    "trade_ts": 200,
                    "leader_wallet": wallet,
                    "conditionId": "condition-b",
                    "outcome_side": "No",
                    "outcome": 0.0,
                },
            ]
        }, file)
    condition_db = tmp_path / "conditions.sqlite"
    connection = sqlite3.connect(condition_db)
    connection.execute(
        """
        CREATE TABLE condition_records (
            condition_id TEXT PRIMARY KEY,
            outcomes_by_index_json TEXT NOT NULL
        )
        """
    )
    connection.executemany(
        "INSERT INTO condition_records VALUES (?, ?)",
        [("condition-a", "[1.0,0.0]"), ("condition-b", "[1.0,0.0]")],
    )
    connection.commit()
    connection.close()

    result = run_audit(
        ledger_path,
        summary_path,
        condition_db,
        sample_size=2,
        seed=7,
    )

    assert result["all_match"] is True
    assert result["matches"] == 2
    assert result["raw_rows_found"] == 2
    assert result["source_ledger_sha256"] == sha256_file(ledger_path)