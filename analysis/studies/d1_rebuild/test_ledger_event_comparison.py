from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from ledger_event_comparison import run_comparison  # type: ignore[import-not-found]  # noqa: E402


def write_ledger(path, rows, run_id):
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump({"run_id": run_id, "params": {"k": 10}, "trades": rows}, file)


def row(return_pct=10.0):
    return {
        "trade_ts": 100,
        "leader_wallet": "0x" + "1" * 40,
        "conditionId": "condition-a",
        "outcome_side": "Yes",
        "follower_return_pct": return_pct,
    }


def test_comparison_requires_identical_common_rows(tmp_path):
    primary = tmp_path / "primary.json.gz"
    sensitivity = tmp_path / "sensitivity.json.gz"
    write_ledger(primary, [row()], "complete_wallets")
    write_ledger(sensitivity, [row()], "all_wallets_sensitivity")

    equal = run_comparison(primary, sensitivity)

    assert equal["exact_match"] is True
    assert equal["shared_events"] == 1

    write_ledger(sensitivity, [row(return_pct=11.0)], "all_wallets_sensitivity")
    changed = run_comparison(primary, sensitivity)

    assert changed["exact_match"] is False
    assert changed["common_events_with_changed_rows"] == 1
    assert changed["changed_field_counts"] == {"follower_return_pct": 1}