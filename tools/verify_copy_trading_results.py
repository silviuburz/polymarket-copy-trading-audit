"""Independently recompute primary summaries from frozen event ledgers."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import t

ROOT = Path(__file__).resolve().parents[1]


def load(path: Path):
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def mean_interval(rows: list[dict], grouping: str) -> dict:
    values = [float(row["follower_return_pct"]) for row in rows]
    mean = statistics.fmean(values)
    sums = defaultdict(float)
    for row, value in zip(rows, values):
        sums[row[grouping]] += value - mean
    groups = len(sums)
    variance = groups / (groups - 1) * sum(value * value for value in sums.values()) / len(rows) ** 2
    half = float(t.ppf(0.975, groups - 1)) * math.sqrt(variance)
    return {"n": len(rows), "n_clusters": groups, "mean_pct": mean,
            "ci95": [mean-half, mean+half]}


def verify(root: Path) -> dict:
    metrics = root / "analysis/metrics_v2"
    reviewer = load(metrics / "reviewer_revision_audit_20260726.json")
    inference = load(metrics / "leader_inference_audit_60d.json")
    checks, inputs = [], {}

    def check(label, actual, expected, digits=2):
        exact = digits is None
        passed = actual == expected if exact else format(actual, f".{digits}f") == format(expected, f".{digits}f")
        checks.append({"label": label, "actual": actual, "expected": expected,
                       "comparison": "exact" if exact else f"equal at {digits} reported decimals",
                       "passed": passed})

    for arm, directory, inference_key in (
        ("historical", "historical_condition_map_sqlite", "historical"),
        ("prospective", "oos_condition_map_sqlite_60d", "oos"),
    ):
        ledger_path = metrics / directory / "complete_wallets_ledger.json.gz"
        inputs[str(ledger_path.relative_to(root))] = hashlib.sha256(ledger_path.read_bytes()).hexdigest()
        all_rows = load(ledger_path)["trades"]
        rows = [row for row in all_rows if row["price_source"] == "oracle_history"]
        summary = load(metrics / directory / "complete_wallets_summary.json")
        for label, selected in (
            ("A_oracle_history", rows),
            ("A_symmetric_mid_0.01_0.99", [row for row in rows if .01 <= row["follower_mid_price"] <= .99]),
        ):
            actual = mean_interval(selected, "leader_wallet")
            target = summary["cells"][label]
            check(f"{arm}.{label}.n", actual["n"], target["n"], None)
            check(f"{arm}.{label}.mean", actual["mean_pct"], target["mean_pct"])
            for i in range(2):
                check(f"{arm}.{label}.ci.{i}", actual["ci95"][i], target["leader_clustered"]["ci95"][i])
        for row in rows:
            if not 0 < float(row["follower_fill_price"]) <= 1:
                raise ValueError(f"invalid ledger price in {arm}")
        arithmetic = [100*(row["outcome"]/row["follower_fill_price"]-1) for row in rows]
        check(f"{arm}.declared_return_arithmetic", statistics.fmean(arithmetic),
              statistics.fmean(row["follower_return_pct"] for row in rows))
        groups = defaultdict(list)
        for row in rows:
            groups[row["leader_wallet"]].append(float(row["follower_return_pct"]))
        means = [statistics.fmean(values) for values in groups.values()]
        equal = statistics.fmean(means)
        half = float(t.ppf(.975,len(means)-1))*statistics.stdev(means)/len(means)**.5
        target = inference[inference_key]["equal_leader"]
        check(f"{arm}.equal_leader.n",len(means),target["n_leaders"],None)
        check(f"{arm}.equal_leader.mean",equal,target["mean_pct"])
        check(f"{arm}.equal_leader.ci.lower",equal-half,target["ci95"][0])
        check(f"{arm}.equal_leader.ci.upper",equal+half,target["ci95"][1])
        for name, selected in (
            ("overall", rows),
            ("below_0_01", [row for row in rows if row["follower_mid_price"] < .01]),
            ("inside_0_01_0_99", [row for row in rows if .01 <= row["follower_mid_price"] <= .99]),
        ):
            target = reviewer["boundary_price_contribution"][arm][name]
            values = [row["follower_return_pct"] for row in selected]
            check(f"{arm}.boundary.{name}.n",len(values),target["n"],None)
            check(f"{arm}.boundary.{name}.contribution",sum(values)/len(rows),target["contribution_to_full_mean_pp"])
        if arm == "prospective":
            target = reviewer["prospective_concentration"]
            shares = sorted((len(values)/len(rows) for values in groups.values()),reverse=True)
            check("concentration.top_two_share",100*sum(shares[:2]),100*target["top_2_share"])
            check("concentration.inverse_hhi",1/sum(value*value for value in shares),target["effective_leaders_inverse_hhi"])
            check("concentration.entropy",math.exp(-sum(value*math.log(value) for value in shares)),target["effective_leaders_entropy"])
            positive=sum(value>0 for value in means); negative=sum(value<0 for value in means)
            p=min(1,2*sum(math.comb(len(means),i) for i in range(min(positive,negative)+1))/2**len(means))
            check("leaders.positive",positive,target["positive_leaders"],None)
            check("leaders.negative",negative,target["negative_leaders"],None)
            check("leaders.sign_test",p,target["two_sided_sign_test_p"],3)
            check("bootstrap.analytic_dominant_inclusion",100*(1-((len(means)-2)/len(means))**len(means)),
                  100*target["bootstrap_dominant_inclusion"]["analytic_at_least_one_dominant_probability"])
    return {
        "schema_version":1,"generated_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scope":"Independent primary-ledger arithmetic and stated one-way interval formulas; not raw capture or every secondary estimator.",
        "inputs":inputs,"checks":checks,"n_checks":len(checks),
        "n_failures":sum(not row["passed"] for row in checks),
    }


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,default=ROOT)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.root.resolve())
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    print(f"independent primary-ledger checks={result['n_checks']} failures={result['n_failures']}")
    for row in result["checks"]:
        if not row["passed"]: print(json.dumps(row))
    return 1 if result["n_failures"] else 0


if __name__=="__main__":
    raise SystemExit(main())
