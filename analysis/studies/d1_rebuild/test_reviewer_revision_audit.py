from __future__ import annotations

import gzip
import json
from datetime import datetime
from pathlib import Path

import pytest

from analysis.studies.d1_rebuild.reviewer_revision_audit import (
    boundary_audit,
    concentration_audit,
    run_audit,
)


def row(
    wallet: str,
    price: float,
    value: float,
    *,
    condition_id: str | None = None,
    outcome_side: str = "Yes",
    outcome: float = 0,
) -> dict:
    return {
        "leader_wallet": wallet,
        "conditionId": condition_id or f"condition-{wallet}",
        "outcome_side": outcome_side,
        "follower_mid_price": price,
        "follower_fill_price": price + 0.01,
        "follower_return_pct": value,
        "price_source": "oracle_history",
        "outcome": outcome,
    }


def write_ledger(path: Path, rows: list[dict]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump({"trades": rows}, handle)


def test_boundary_audit_attributes_full_mean() -> None:
    rows = [row("a", 0.005, -100), row("b", 0.5, 10), row("b", 0.99, 20)]
    result = boundary_audit(rows)
    assert result["below_0_01"]["n"] == 1
    assert result["above_0_99"]["n"] == 0
    assert result["inside_0_01_0_99"]["n"] == 2
    assert result["accounting_check_pp"] == result["overall"]["mean_pct"]


def test_boundary_calibration_reports_expectation_without_independence_claim() -> None:
    rows = [
        row("a", 0.005, -100, condition_id="shared"),
        row("b", 0.004, -100, condition_id="shared"),
        row("c", 0.008, -100, condition_id="other"),
        row("d", 0.5, 10),
    ]

    result = boundary_audit(rows)["below_0_01_calibration_benchmark"]

    assert result["n_event_rows"] == 3
    assert result["expected_event_row_winners"] == pytest.approx(0.017)
    assert result["expected_contribution_to_full_mean_pp"] == pytest.approx(
        (-66.6666667 - 71.4285714 - 55.5555556) / 4,
        abs=1e-6,
    )
    assert result["unique_condition_sides"] == 2
    assert result["repeated_condition_side_groups"] == 1
    assert result["max_condition_side_multiplicity"] == 2
    assert "zero_winner_probability" not in result
    assert result["max_fill_identity_error"] == 0


def test_concentration_audit_reports_effective_count_and_bootstrap() -> None:
    rows = [
        *[row("a", 0.5, 20) for _ in range(8)],
        *[row("b", 0.5, 10) for _ in range(7)],
        row("c", 0.5, -10),
    ]
    result = concentration_audit(rows)
    assert result["n_leaders"] == 3
    assert result["top_2_share"] == 0.9375
    assert 2 < result["effective_leaders_inverse_hhi"] < 3
    assert result["positive_leaders"] == 2
    assert result["negative_leaders"] == 1
    bootstrap = result["bootstrap_dominant_inclusion"]
    assert 0 < bootstrap["at_least_one_dominant_share"] <= 1
    assert bootstrap["draws"] == 10_000
    assert bootstrap["top_1_only"]["mean_pct"] > bootstrap["top_2_only"]["mean_pct"]


def test_run_audit_writes_source_hashed_output(tmp_path: Path) -> None:
    historical = tmp_path / "historical.json.gz"
    oos = tmp_path / "oos.json.gz"
    transfer = tmp_path / "transfer.json"
    output = tmp_path / "audit.json"
    write_ledger(historical, [row("h", 0.005, -100), row("h", 0.5, 10)])
    write_ledger(
        oos,
        [
            *[row("a", 0.5, 20) for _ in range(4)],
            *[row("b", 0.5, 10) for _ in range(3)],
            row("c", 0.5, -5),
        ],
    )
    transfer.write_text(json.dumps({
        "prospective_arm": {
            "activity_prevalence": {
                "MAKER_REBATE": {"follow_events_from_recipient_leaders": 5}
            }
        }
    }), encoding="utf-8")

    result = run_audit(historical, oos, transfer, output)

    assert output.is_file()
    assert result["maker_rebate_rank_deduction"]["deduction_is_unique"] is True
    persisted = json.loads(output.read_text(encoding="utf-8"))
    assert len(persisted["sources"]["oos_ledger_sha256"]) == 64


def test_committed_policy_freeze_matches_final_summary() -> None:
    root = Path(__file__).resolve().parents[3]
    freeze_path = root / "analysis" / "metrics_v2" / "policy_freeze_20260522.json"
    summary_path = (
        root / "analysis" / "metrics_v2" / "oos_condition_map_sqlite_60d"
        / "complete_wallets_summary.json"
    )
    if not freeze_path.is_file() or not summary_path.is_file():
        pytest.skip("policy-freeze cross-check requires the Tier-2 evidence overlay")
    freeze = json.loads(freeze_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    committed_at = datetime.fromisoformat(
        freeze["development_history"]["final_pre_window_design_record"]
        ["committed_at"]
    )
    start = datetime.fromisoformat(
        freeze["prospective_window"]["start"] + "T00:00:00+00:00"
    )

    assert committed_at < start
    assert freeze["policy_parameters"] == summary["params"]
    assert freeze["locked_universe"]["n_wallets"] == summary["event_store_counts"]["wallets"]
    assert freeze["final_run_cross_check"]["source_summary_sha256"] == (
        summary["source_summary_sha256"]
    )