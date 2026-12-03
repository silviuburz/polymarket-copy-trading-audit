from __future__ import annotations

from collections import Counter

from analysis.studies.d1_rebuild.wi213_leaderboard_transfer_audit import (
    aggregate_accounting,
    classify_accounting,
    summarize_arm_activity,
)


def test_classify_accounting_identifies_transfer_exclusion():
    result = classify_accounting(
        leaderboard_before=90.0,
        leaderboard_after=90.0,
        closed_realized_pnl=100.0,
        open_cash_pnl=-10.0,
        maker_rebate_usdc=5.0,
        generic_reward_usdc=2.0,
        closed_complete=True,
        transfer_history_complete=True,
    )

    assert result["position_only_error_usd"] == 0.0
    assert result["position_plus_all_transfers_error_usd"] == -7.0
    assert result["position_identity_matches"] is True
    assert result["usable_for_transfer_inclusion_test"] is True
    assert result["adding_transfers_improves_fit"] is False
    assert result["transfer_exclusion_evidence"] is True


def test_classify_accounting_rejects_moving_snapshot():
    result = classify_accounting(
        leaderboard_before=90.0,
        leaderboard_after=91.0,
        closed_realized_pnl=100.0,
        open_cash_pnl=-10.0,
        maker_rebate_usdc=5.0,
        generic_reward_usdc=2.0,
        closed_complete=True,
        transfer_history_complete=True,
    )

    assert result["snapshot_stable"] is False
    assert result["eligible_stable_and_complete"] is False
    assert result["usable_for_transfer_inclusion_test"] is False
    assert result["transfer_exclusion_evidence"] is False


def test_aggregate_accounting_uses_only_gated_rows():
    matching = {
        "accounting": {
            "eligible_stable_and_complete": True,
            "endpoint_snapshot_aligned": True,
            "usable_for_transfer_inclusion_test": True,
            "position_identity_matches": True,
            "transfer_exclusion_evidence": True,
            "adding_transfers_improves_fit": False,
            "public_maker_rebate_usdc": 2.0,
            "public_generic_reward_usdc": 0.0,
            "position_only_error_usd": 0.001,
        }
    }
    unstable = {
        "accounting": {
            "eligible_stable_and_complete": False,
            "endpoint_snapshot_aligned": False,
            "usable_for_transfer_inclusion_test": False,
            "position_identity_matches": False,
            "transfer_exclusion_evidence": False,
            "adding_transfers_improves_fit": False,
            "public_maker_rebate_usdc": 0.0,
            "public_generic_reward_usdc": 0.0,
            "position_only_error_usd": 100.0,
        }
    }

    result = aggregate_accounting([matching, unstable])

    assert result["n_attempted"] == 2
    assert result["n_eligible_stable_and_complete"] == 1
    assert result["n_endpoint_snapshot_aligned"] == 1
    assert result["n_transfer_exclusion_evidence"] == 1
    assert result["max_abs_position_only_error_among_aligned_rows_usd"] == 0.001


def test_arm_activity_summary_weights_follow_events(monkeypatch):
    payloads = {
        ("leader-a", "MAKER_REBATE"): [
            {"timestamp": 150, "usdcSize": 3.0, "conditionId": ""}
        ],
        ("leader-b", "MAKER_REBATE"): [],
        ("leader-a", "REWARD"): [],
        ("leader-b", "REWARD"): [
            {"timestamp": 170, "usdcSize": 4.0, "conditionId": ""}
        ],
    }

    def fake_collect(wallet, activity_type):
        rows = payloads[(wallet, activity_type)]
        timestamps = [row["timestamp"] for row in rows]
        return {
            "rows": rows,
            "n": len(rows),
            "sum_usdc": sum(row["usdcSize"] for row in rows),
            "saturated": False,
            "newest_ts": max(timestamps) if timestamps else None,
            "oldest_ts": min(timestamps) if timestamps else None,
            "nonempty_condition_ids": 0,
        }

    monkeypatch.setattr(
        "analysis.studies.d1_rebuild.wi213_leaderboard_transfer_audit.collect_activity",
        fake_collect,
    )
    result = summarize_arm_activity(
        ["leader-a", "leader-b"],
        Counter({"leader-a": 9, "leader-b": 1}),
        start_ts=100,
        end_ts=200,
    )

    assert result["MAKER_REBATE"]["share_of_leaders"] == 0.5
    assert result["MAKER_REBATE"][
        "share_of_follow_events_from_recipient_leaders"
    ] == 0.9
    assert result["REWARD"]["public_activity_label"].startswith(
        "generic reward"
    )
