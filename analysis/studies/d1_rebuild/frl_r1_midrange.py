"""Midrange-only Brier ranking for Table 4 (FRL revision, pre-specification Section 7; A5).

Rule (Section 7.1): the baseline Brier rule (90-day lookback by settlement, settlement before the
ranking time, daily top ten, one-hour target delay, USD 0.01 premium, the same follow cap), but the
score uses only resolved positions whose average price is in [0.15, 0.85] (the Fig. 3B band of
``wi210_persistence_style_audit.py``), with at least 10 such positions. If fewer than ten wallets
qualify on a day, all qualifying wallets are selected (``Context.select`` takes the first ten).

The average price of each scoring row comes from the methods-expansion economics companion
(``score_economics.average_price``, joined by ``resolution_id``). The run uses the frozen
methods-expansion inputs read-only: each arm's simulation context is copied to a new folder, and
quotes not in any frozen cache are fetched into a new cache (A5). Each arm first reruns the
published baseline Brier case as a parity check. Arms (Section 7.2): historical, Days 1-60
(``prospective60``), and Days 1-150 (``prospective150``).
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from analysis.studies.d1_rebuild.methods_expansion_simulator import DAY, Context, Execution, Selection, return_summary

logger = logging.getLogger("frl_r1_midrange")

METRIC = "brier_midrange"
MIDRANGE = (0.15, 0.85)
PRESPEC_COMMIT = "18755d8"
ARMS = {
    "historical": ("analysis/data/historical_event_store_v2.sqlite", "derived/historical_economics.sqlite"),
    "prospective60": ("analysis/data/oos_event_store_60d_v1.sqlite", "derived/prospective_economics.sqlite"),
    "prospective150": ("derived/oos_event_store_150d_v1.sqlite", "derived/prospective_150d_economics.sqlite"),
}
PUBLISHED_BASELINE = {"historical": (3809, -10.29), "prospective60": (1470, 20.53), "prospective150": (3246, 15.52)}


class MidrangeContext(Context):
    """Context with each scoring row's average price, for the midrange metric."""

    def _prepare(self):
        super()._prepare()
        self.db.execute("ATTACH DATABASE ? AS econ", (self.economics.resolve().as_uri() + "?mode=ro",))
        self.average_prices, self.missing_average_prices = {}, 0
        for unit in self.wallets:
            values = [row[0] for row in self.db.execute(
                """SELECT e.average_price FROM score_facts s LEFT JOIN econ.score_economics e USING(resolution_id)
                   WHERE s.unit=? ORDER BY s.ts, s.resolution_id""", (unit,))]
            prices = np.array([np.nan if value is None else float(value) for value in values], dtype=float)
            if len(prices) != len(self.score_columns[unit]):
                raise ValueError(f"average prices do not align with the score rows of unit {unit}")
            self.missing_average_prices += int(np.isnan(prices).sum())
            self.average_prices[unit] = prices
        self.db.execute("DETACH DATABASE econ")
        logger.info("%s average prices loaded; rows without an average price %d", self.arm,
                    self.missing_average_prices)

    def _features(self, metric: str, lookback: int) -> list:
        if metric != METRIC:
            return super()._features(metric, lookback)
        low, high = MIDRANGE
        by_day = [[] for _ in self.days]
        for unit, array in self.score_columns.items():
            prices = self.average_prices[unit]
            kept = array[(prices >= low) & (prices <= high)]
            clocks = kept[:, 0]
            left = np.searchsorted(clocks, self.times - lookback * DAY, side="left")
            right = np.searchsorted(clocks, self.times, side="left")
            buys = self.buy_times[unit]
            recent_buy = np.searchsorted(buys, self.times, side="left") - np.searchsorted(buys, self.times - 14 * DAY, side="left")
            trailing_buy = np.searchsorted(buys, self.times, side="left") - np.searchsorted(buys, self.times - lookback * DAY, side="left")
            for i, (start, stop) in enumerate(zip(left, right, strict=True)):
                count = int(stop - start)
                if not count:
                    continue
                score = sum(kept[start:stop, 1].tolist()) / count
                by_day[i].append((score, self.wallets[unit], unit, count, int(recent_buy[i]), int(trailing_buy[i])))
        return by_day


def table_cells(result: dict, accepted: list[dict], eligible: list[int]) -> dict:
    from analysis.studies.d1_rebuild.leader_price_floor_audit import apply_floor

    priced, exits = apply_floor(accepted, "leader_fill_floor", 0.01)
    floor = return_summary(priced)
    stub = result["full_support"]
    funnel = result["selection_funnel"]
    return {
        "selected_wallets": funnel["distinct_selected_leaders"],
        "active_pct": funnel["forward_activity_survival"]["pct_selected_leaders_with_accepted_follow"],
        "n": stub["n"], "leaders": stub["leaders"], "effective_hhi": stub["effective_hhi"],
        "stub_mean_pct": stub["mean_pct"], "stub_ci95": stub["ci95"],
        "stub_equal_leader_pct": stub["equal_leader"]["mean_pct"],
        "floor_mean_pct": floor["mean_pct"], "floor_ci95": floor["ci95"],
        "floor_equal_leader_pct": floor["equal_leader"]["mean_pct"],
        "floor_drop_top_two": {k: floor["drop_top_two"][k] for k in ("n", "leaders", "mean_pct", "ci95")},
        "floor_first_exit": dict(exits), "top_2_share": stub.get("top_2_share"),
        "positive_leaders": floor.get("positive_leaders"), "negative_leaders": floor.get("negative_leaders"),
        "daily_qualifying_wallets": {"median": statistics.median(eligible), "minimum": min(eligible),
                                     "days": len(eligible)} if eligible else None,
    }


def run_arm(args, arm: str) -> dict:
    from analysis.clients.price_history_v2 import ExpansionPriceClient
    from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records
    from analysis.studies.d1_rebuild.methods_expansion_runner import CLOB_MINIMUM_INTERVAL, frozen_quotes, run_case

    workspace, root = args.workspace, args.root
    source_rel, economics_rel = ARMS[arm]
    source = (root if source_rel.startswith("analysis/") else workspace) / source_rel
    economics = workspace / economics_rel
    context_dir = args.out / "contexts" / arm
    target = context_dir / "simulation_context.sqlite"
    if not target.exists():
        context_dir.mkdir(parents=True, exist_ok=True)
        frozen_context = workspace / "contexts" / arm / "simulation_context.sqlite"
        if Path(str(frozen_context) + "-wal").exists() and Path(str(frozen_context) + "-wal").stat().st_size:
            raise ValueError(f"frozen context {arm} has an unmerged WAL file; refusing to copy")
        logger.info("%s copying the frozen simulation context (%.1f GB)", arm, frozen_context.stat().st_size / 1e9)
        shutil.copy2(frozen_context, target)
    context = MidrangeContext(source, economics, context_dir, arm,
                              clock_overlay=workspace / "STRICT_CLOCK_RECONCILIATION.json",
                              entity_exclusions=workspace / "ENTITY_EXCLUSIONS.json")
    frozen, _ = frozen_quotes(root, arm)
    expansion_root = args.out / "expansion_quote_roots" / arm
    link = expansion_root / "analysis" / "data" / "price_history"
    if not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(workspace / "new_quote_cache" / arm / "price_history", target_is_directory=True)
    client = ExpansionPriceClient(args.out / "quote_cache" / arm, [
        root / "artifacts/rsos-investigations-20261025/supplemental_cache",
        root / "artifacts/cleanroom-validation-methods-v2-definitive", root, expansion_root,
    ], live=not args.offline)
    client.rate_limit_seconds = CLOB_MINIMUM_INTERVAL
    evidence_dir = args.out / "evidence" / arm
    evidence_dir.mkdir(parents=True, exist_ok=True)
    out = {"arm": arm, "missing_average_prices": context.missing_average_prices,
           "quote_dependency_sha256": client.dependency_fingerprint}
    try:
        for label, selection in (("baseline_brier", Selection()), ("midrange_brier", Selection(metric=METRIC))):
            started = time.time()
            result = run_case(context, selection, Execution(), client, evidence_dir, frozen)
            accepted = [row for row in candidate_records(evidence_dir / result["evidence_file"])
                        if row["first_exit"] == "accepted" and row["source"] == "history"]
            _, chosen = context.select(selection)
            eligible = [count for day, count in zip(chosen["days"], chosen["eligible_counts"], strict=True)
                        if context.start // DAY <= day <= context.end // DAY]
            out[label] = {"case_id": result["case_id"], "evidence_sha256": result["evidence_sha256"],
                          "first_exit": result["first_exit"], **table_cells(result, accepted, eligible)}
            logger.info("%s %s done in %.1f min: %s", arm, label, (time.time() - started) / 60,
                        {k: out[label][k] for k in ("selected_wallets", "active_pct", "n", "effective_hhi",
                                                    "stub_mean_pct", "floor_mean_pct", "floor_equal_leader_pct")})
    finally:
        client.close()
        context.db.close()
    expected_n, expected_mean = PUBLISHED_BASELINE[arm]
    baseline = out["baseline_brier"]
    out["baseline_parity"] = {"expected_n": expected_n, "expected_stub_mean_pct": expected_mean,
                              "observed_n": baseline["n"], "observed_stub_mean_pct": baseline["stub_mean_pct"],
                              "passed": baseline["n"] == expected_n and abs(baseline["stub_mean_pct"] - expected_mean) < 0.005}
    logger.info("%s baseline parity %s", arm, out["baseline_parity"])
    if not out["baseline_parity"]["passed"]:
        raise ValueError(f"{arm}: the rerun baseline does not reproduce the published case")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True, help="frozen project root (read-only)")
    parser.add_argument("--workspace", type=Path, required=True, help="frozen methods-expansion workspace (read-only)")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--arms", default="prospective60,historical,prospective150")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(args.out / "frl_r1_midrange.log"), logging.StreamHandler(sys.stdout)])
    logger.info("pre-specification %s, Section 7; arms %s", PRESPEC_COMMIT, args.arms)
    results = {}
    summary_path = args.out / "frl_r1_midrange_summary.json"
    if summary_path.exists():
        results = json.loads(summary_path.read_text(encoding="utf-8"))["arms"]
    for arm in args.arms.split(","):
        results[arm] = run_arm(args, arm)
        summary_path.write_text(json.dumps({
            "prespecification_commit": PRESPEC_COMMIT, "rule": {"metric": METRIC, "average_price_band": MIDRANGE,
                                                                "lookback_days": 90, "minimum_positions": 10, "top_k": 10},
            "updated_utc": datetime.now(timezone.utc).isoformat(), "arms": results}, indent=1), encoding="utf-8")
    logger.info("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
