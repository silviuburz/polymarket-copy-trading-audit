"""Audit reviewer-facing concentration and boundary-price claims."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HISTORICAL = (
    ROOT / "analysis" / "metrics_v2" / "historical_condition_map_sqlite"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_OOS = (
    ROOT / "analysis" / "metrics_v2" / "oos_condition_map_sqlite_60d"
    / "complete_wallets_ledger.json.gz"
)
DEFAULT_TRANSFER = (
    ROOT / "analysis" / "metrics_v2"
    / "wi213_leaderboard_transfer_audit_60d.json"
)
DEFAULT_OUT = (
    ROOT / "analysis" / "metrics_v2"
    / "reviewer_revision_audit_20260726.json"
)
BOOTSTRAP_SEED = 20260713
BOOTSTRAP_DRAWS = 10_000


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_headline(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    return [
        row for row in payload.get("trades", [])
        if row.get("price_source") == "oracle_history"
    ]


def return_summary(rows: list[dict], denominator: int) -> dict:
    values = [float(row["follower_return_pct"]) for row in rows]
    return {
        "n": len(rows),
        "share": round(len(rows) / denominator, 8) if denominator else None,
        "mean_pct": round(statistics.fmean(values), 6) if values else None,
        "sum_return_pp": round(sum(values), 6),
        "contribution_to_full_mean_pp": (
            round(sum(values) / denominator, 6) if denominator else None
        ),
    }


def boundary_calibration_benchmark(rows: list[dict], denominator: int) -> dict:
    expected_returns = []
    winner_shifts = []
    condition_sides = []
    conditions = []
    fill_identity_errors = []
    observed_winners = 0
    for row in rows:
        mid_price = float(row["follower_mid_price"])
        fill_price = float(row["follower_fill_price"])
        if not 0 < fill_price <= 1:
            raise ValueError(f"invalid follower fill price: {fill_price}")
        condition_id = str(row["conditionId"]).lower()
        outcome_side = str(row["outcome_side"])
        conditions.append(condition_id)
        condition_sides.append((condition_id, outcome_side))
        observed_winners += int(float(row["outcome"]) == 1.0)
        expected_returns.append(100 * (mid_price / fill_price - 1))
        winner_shifts.append(100 / fill_price / denominator)
        fill_identity_errors.append(abs(fill_price - (mid_price + 0.01)))

    multiplicities = Counter(condition_sides)
    return {
        "assumption": "Each observed mid-price is used as that event row's win probability.",
        "n_event_rows": len(rows),
        "observed_winner_rows": observed_winners,
        "expected_event_row_winners": round(
            sum(float(row["follower_mid_price"]) for row in rows), 6
        ),
        "expected_stratum_mean_pct": (
            round(statistics.fmean(expected_returns), 6) if rows else None
        ),
        "expected_contribution_to_full_mean_pp": (
            round(sum(expected_returns) / denominator, 6) if denominator else None
        ),
        "unique_condition_sides": len(multiplicities),
        "unique_conditions": len(set(conditions)),
        "repeated_condition_side_groups": sum(
            count > 1 for count in multiplicities.values()
        ),
        "rows_beyond_unique_condition_sides": len(rows) - len(multiplicities),
        "max_condition_side_multiplicity": max(multiplicities.values(), default=0),
        "winner_shift_full_mean_pp": {
            "minimum": round(min(winner_shifts), 6) if rows else None,
            "median": round(statistics.median(winner_shifts), 6) if rows else None,
            "maximum": round(max(winner_shifts), 6) if rows else None,
        },
        "max_fill_identity_error": round(max(fill_identity_errors), 12) if rows else None,
        "dependence_note": (
            "Expected event-row winners uses linearity of expectation. No row-level "
            "independence probability is reported because condition-side keys repeat and "
            "distinct conditions can also be related."
        ),
    }


def boundary_audit(rows: list[dict]) -> dict:
    below = [row for row in rows if float(row["follower_mid_price"]) < 0.01]
    above = [row for row in rows if float(row["follower_mid_price"]) > 0.99]
    inside = [
        row for row in rows
        if 0.01 <= float(row["follower_mid_price"]) <= 0.99
    ]
    overall = return_summary(rows, len(rows))
    return {
        "overall": overall,
        "below_0_01": return_summary(below, len(rows)),
        "above_0_99": return_summary(above, len(rows)),
        "inside_0_01_0_99": return_summary(inside, len(rows)),
        "below_0_01_calibration_benchmark": boundary_calibration_benchmark(
            below, len(rows)
        ),
        "accounting_check_pp": round(
            return_summary(below, len(rows))["contribution_to_full_mean_pp"]
            + return_summary(above, len(rows))["contribution_to_full_mean_pp"]
            + return_summary(inside, len(rows))["contribution_to_full_mean_pp"],
            6,
        ),
    }


def exact_sign_test(positive: int, negative: int) -> float | None:
    total = positive + negative
    if total == 0:
        return None
    tail = min(positive, negative)
    probability = 2 * sum(math.comb(total, k) for k in range(tail + 1)) / 2**total
    return min(1.0, probability)


def percentile(values: list[float], probability: float) -> float:
    ordered = sorted(values)
    return ordered[int(probability * (len(ordered) - 1))]


def bootstrap_inclusion_audit(
    clusters: dict[str, list[float]],
    dominant: list[str],
    n_bootstrap: int = BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
) -> dict:
    wallets = list(clusters)
    rows = [(sum(clusters[wallet]), len(clusters[wallet])) for wallet in wallets]
    dominant_indices = [wallets.index(wallet) for wallet in dominant]
    rng = random.Random(seed)
    grouped: dict[str, list[float]] = defaultdict(list)
    for _ in range(n_bootstrap):
        indices = [rng.randrange(len(rows)) for _ in rows]
        includes = [index in indices for index in dominant_indices]
        label = (
            "both" if all(includes)
            else "top_1_only" if includes[0]
            else "top_2_only" if includes[1]
            else "neither"
        )
        grouped[label].append(
            sum(rows[index][0] for index in indices)
            / sum(rows[index][1] for index in indices)
        )

    output = {}
    for label in ("both", "top_1_only", "top_2_only", "neither"):
        values = grouped[label]
        output[label] = {
            "draws": len(values),
            "share": round(len(values) / n_bootstrap, 8),
            "mean_pct": round(statistics.fmean(values), 6),
            "median_pct": round(statistics.median(values), 6),
            "positive_share": round(sum(value > 0 for value in values) / len(values), 8),
            "ci95": [
                round(percentile(values, 0.025), 6),
                round(percentile(values, 0.975), 6),
            ],
        }
    output["at_least_one_dominant_share"] = round(
        1 - output["neither"]["share"], 8
    )
    output["analytic_at_least_one_dominant_probability"] = round(
        1 - ((len(rows) - 2) / len(rows)) ** len(rows), 8
    )
    output["seed"] = seed
    output["draws"] = n_bootstrap
    return output


def concentration_audit(rows: list[dict]) -> dict:
    clusters: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        clusters[str(row["leader_wallet"]).lower()].append(
            float(row["follower_return_pct"])
        )
    leaders = sorted(clusters, key=lambda wallet: (-len(clusters[wallet]), wallet))
    panel = []
    for rank, wallet in enumerate(leaders, 1):
        values = clusters[wallet]
        panel.append({
            "rank": rank,
            "n": len(values),
            "event_share": round(len(values) / len(rows), 8),
            "mean_pct": round(statistics.fmean(values), 6),
            "sign": "positive" if statistics.fmean(values) > 0 else "negative",
        })
    shares = [entry["event_share"] for entry in panel]
    positive = sum(entry["sign"] == "positive" for entry in panel)
    negative = sum(entry["sign"] == "negative" for entry in panel)
    return {
        "n_events": len(rows),
        "n_leaders": len(leaders),
        "top_1_share": round(shares[0], 8),
        "top_2_share": round(sum(shares[:2]), 8),
        "herfindahl": round(sum(share**2 for share in shares), 8),
        "effective_leaders_inverse_hhi": round(1 / sum(share**2 for share in shares), 8),
        "effective_leaders_entropy": round(
            math.exp(-sum(share * math.log(share) for share in shares)), 8
        ),
        "positive_leaders": positive,
        "negative_leaders": negative,
        "two_sided_sign_test_p": round(exact_sign_test(positive, negative), 8),
        "anonymous_leader_panel": panel,
        "bootstrap_dominant_inclusion": bootstrap_inclusion_audit(
            clusters,
            leaders[:2],
        ),
    }


def transfer_rank_audit(transfer_path: Path, panel: list[dict]) -> dict:
    transfer = json.loads(transfer_path.read_text(encoding="utf-8"))
    recipient_events = int(
        transfer["prospective_arm"]["activity_prevalence"]["MAKER_REBATE"]
        ["follow_events_from_recipient_leaders"]
    )
    top_1 = panel[0]["n"]
    top_2 = panel[1]["n"]
    other = sum(entry["n"] for entry in panel[2:])
    top_1_must_be_recipient = recipient_events > top_2 + other
    top_2_must_be_recipient = recipient_events > top_1 + other
    both_cannot_be_recipients = recipient_events < top_1 + top_2
    return {
        "recipient_leader_follow_events": recipient_events,
        "top_1_follow_events": top_1,
        "top_2_follow_events": top_2,
        "all_other_follow_events": other,
        "top_1_is_recipient": top_1_must_be_recipient,
        "top_2_is_recipient": top_2_must_be_recipient,
        "both_cannot_be_recipients": both_cannot_be_recipients,
        "deduction_is_unique": (
            top_1_must_be_recipient
            and not top_2_must_be_recipient
            and both_cannot_be_recipients
        ),
    }


def run_audit(
    historical_path: Path,
    oos_path: Path,
    transfer_path: Path,
    out_path: Path,
) -> dict:
    historical = load_headline(historical_path)
    oos = load_headline(oos_path)
    concentration = concentration_audit(oos)
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": {
            "historical_ledger": str(historical_path),
            "historical_ledger_sha256": sha256_file(historical_path),
            "oos_ledger": str(oos_path),
            "oos_ledger_sha256": sha256_file(oos_path),
            "transfer_audit": str(transfer_path),
            "transfer_audit_sha256": sha256_file(transfer_path),
        },
        "boundary_price_contribution": {
            "historical": boundary_audit(historical),
            "prospective": boundary_audit(oos),
        },
        "prospective_concentration": concentration,
        "maker_rebate_rank_deduction": transfer_rank_audit(
            transfer_path,
            concentration["anonymous_leader_panel"],
        ),
        "interpretation": {
            "bootstrap": (
                "Dominant-leader inclusion makes the event-weighted cluster bootstrap "
                "descriptive rather than controlling evidence for broad-leader generalization."
            ),
            "boundary": (
                "The sub-one-cent stratum explains most, but not all, of the historical loss."
            ),
        },
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_suffix(out_path.suffix + ".tmp")
    temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    temporary.replace(out_path)
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical", type=Path, default=DEFAULT_HISTORICAL)
    parser.add_argument("--oos", type=Path, default=DEFAULT_OOS)
    parser.add_argument("--transfer", type=Path, default=DEFAULT_TRANSFER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    result = run_audit(args.historical, args.oos, args.transfer, args.out)
    print(json.dumps({
        "historical_boundary": result["boundary_price_contribution"]["historical"],
        "prospective_concentration": result["prospective_concentration"],
        "maker_rebate_rank_deduction": result["maker_rebate_rank_deduction"],
    }, indent=2))


if __name__ == "__main__":
    main()