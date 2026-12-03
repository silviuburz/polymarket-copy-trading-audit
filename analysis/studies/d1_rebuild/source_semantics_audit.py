"""Audit scoring joins, input domains, and bounded-price ranking sensitivity."""
from __future__ import annotations

import argparse
from array import array
from bisect import bisect_left
import gzip
import hashlib
import io
import json
import logging
import math
import sqlite3
import sys
from collections import Counter,defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.leader_inference_audit import sha256_file
from analysis.studies.d1_rebuild.oos_sqlite_study import iter_chunks, load_condition_records
from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome

logger = logging.getLogger("source_semantics")


def sorted_series(times: array,*values: array) -> tuple[array,...]:
    order=sorted(range(len(times)),key=lambda index:(times[index],values[0][index]))
    return tuple(array(column.typecode,(column[index] for index in order))
                 for column in (times,*values))


def selected(series: dict, timestamp: int, mode: str) -> list[str]:
    scores=[]
    for wallet,columns in series.items():
        times=columns[3] if mode=="exclude" else columns[0]
        losses=columns[4] if mode=="exclude" else columns[2] if mode=="clip" else columns[1]
        lower=bisect_left(times,timestamp-90*86400)
        upper=bisect_left(times,timestamp)
        count=upper-lower
        if count>=10:
            scores.append((sum(losses[lower:upper])/count,wallet))
    return [wallet for _,wallet in sorted(scores)[:10]]


def ranking_sensitivity(connection: sqlite3.Connection,series: dict,unit_order: dict) -> dict:
    for wallet,columns in series.items():
        series[wallet]=(
            *sorted_series(*columns[:3]),
            *sorted_series(*columns[3:]),
        )
    offsets=Counter()
    stored_rows=0
    float_differences=0
    loss_mismatches=[]
    loss_mismatch_count=0
    maximum_relative_error=0.0
    tolerance=8*sys.float_info.epsilon
    for wallet,timestamp,loss in connection.execute(
        """SELECT w.wallet,r.resolution_ts,r.brier FROM resolution_events r
           JOIN source_wallets w USING(wallet_id) WHERE w.complete=1
           ORDER BY w.wallet,r.resolution_ts,r.brier"""
    ):
        columns=series[wallet]
        index=offsets[wallet]
        if index>=len(columns[0]) or columns[0][index]!=timestamp:
            observed=(columns[0][index],columns[1][index]) if index<len(columns[0]) else None
            raise ValueError(f"raw scoring multiset differs at timestamp {timestamp}: raw={observed}, stored={(timestamp,loss)}")
        observed=columns[1][index]
        float_differences+=observed!=loss
        error=abs(observed-loss)/max(abs(observed),abs(loss)) if observed or loss else 0.0
        maximum_relative_error=max(maximum_relative_error,error)
        if not math.isclose(observed,loss,rel_tol=tolerance,abs_tol=0.0):
            loss_mismatch_count+=1
            if len(loss_mismatches)<10:
                loss_mismatches.append({"resolution_ts":timestamp,"raw_loss":observed,"stored_loss":loss})
        offsets[wallet]+=1
        stored_rows+=1
    if stored_rows!=sum(len(columns[0]) for columns in series.values()):
        raise ValueError("raw scoring row count differs from the frozen store")
    times=[row[0] for row in connection.execute(
        """SELECT MIN(t.ts) FROM trade_events t JOIN source_wallets w USING(wallet_id)
           WHERE w.complete=1 GROUP BY CAST(t.ts/86400 AS INTEGER) ORDER BY MIN(t.ts)"""
    )]
    if not times:
        raise ValueError("frozen study has no daily ranking times")
    modes={name:{"days_with_leaders":0,"days_changed":0,"rank_order_changed":0,
                 "overlaps":[],"daily":[]} for name in ("clip","exclude")}
    for timestamp in times:
        baseline=selected(series,timestamp,"raw")
        for name,summary in modes.items():
            alternative=selected(series,timestamp,name)
            union=set(baseline)|set(alternative)
            if union:
                overlap=len(set(baseline)&set(alternative))/len(union)
                summary["days_with_leaders"]+=1
                summary["days_changed"]+=set(baseline)!=set(alternative)
                summary["rank_order_changed"]+=baseline!=alternative
                summary["overlaps"].append(overlap)
                summary["daily"].append({
                    "ranking_ts":timestamp,"jaccard":overlap,
                    "raw_selection_sha256":hashlib.sha256(json.dumps([unit_order[w] for w in baseline]).encode()).hexdigest(),
                    "alternative_selection_sha256":hashlib.sha256(json.dumps([unit_order[w] for w in alternative]).encode()).hexdigest(),
                })
    for summary in modes.values():
        overlaps=summary.pop("overlaps")
        summary["mean_daily_jaccard"]=sum(overlaps)/len(overlaps) if overlaps else None
    return {
        "scoring_rows_reconciled":stored_rows,
        "raw_scoring_multiset_matches_frozen_store":loss_mismatch_count==0,
        "loss_relative_tolerance":tolerance,
        "maximum_relative_loss_error":maximum_relative_error,
        "nonidentical_float_losses":float_differences,
        "loss_mismatch_count":loss_mismatch_count,
        "loss_mismatch_examples":loss_mismatches,
        "ranking_times":len(times),
        "ranking_timestamps":times,
        "fingerprint_encoding":"Ordered arm-specific numeric unit indices, preserving original wallet-string tie order; no cross-arm identity claim.",
        "policy":"First processed complete-wallet trade each UTC day; prior resolutions, trailing 90 days, minimum 10 rows, lowest 10 mean losses, wallet tie-break.",
        "scope":"Post-window feature-domain diagnostic, not a new follow-return backtest. Clip replaces finite out-of-range averages by the nearest endpoint; exclude omits those rows.",
        "comparisons":modes,
    }


def write_analysis_inputs(path: Path,arm: str,series: dict,unit_order: dict,
                          histogram: Counter,times: list[int]) -> dict:
    path.parent.mkdir(parents=True,exist_ok=True)
    header={
        "schema_version":1,"arm":arm,"producer_sha256":sha256_file(Path(__file__)),
        "scope":"Numeric-only sufficient inputs for domain and ranking checks; unit indices preserve tie order and do not identify cross-arm wallets.",
        "columns":["timestamps","raw_losses","clipped_losses","valid_timestamps","valid_losses"],
        "ranking_times":times,"price_histogram":sorted(histogram.items()),
    }
    with path.open("wb") as raw:
        with gzip.GzipFile(filename="",fileobj=raw,mode="wb",mtime=0) as compressed:
            with io.TextIOWrapper(compressed,encoding="utf-8",newline="\n") as handle:
                handle.write(json.dumps(header,separators=(",",":"),allow_nan=False)[:-1]+',"units":[')
                for number,wallet in enumerate(sorted(series)):
                    if number:
                        handle.write(",")
                    json.dump({"unit":unit_order[wallet],"values":[list(column) for column in series[wallet]]},
                              handle,separators=(",",":"),allow_nan=False)
                handle.write("]}\n")
    return {"file":path.name,"bytes":path.stat().st_size,"sha256":sha256_file(path)}


def run(root: Path,output_dir: Path) -> dict:
    condition_path = root / "analysis/data/condition_resolution_map_v2.sqlite"
    result = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256": sha256_file(Path(__file__)),
        "condition_store_sha256": sha256_file(condition_path),
        "scope": "All complete-wallet raw closed-position rows within each stored score window; eligibility uses frozen condition records.",
        "arms": {},
    }
    with sqlite3.connect(condition_path.as_uri() + "?mode=ro", uri=True) as conditions:
        for arm, filename in (
            ("historical", "historical_event_store_v2.sqlite"),
            ("prospective", "oos_event_store_60d_v1.sqlite"),
        ):
            store = root / "analysis/data" / filename
            with sqlite3.connect(store.as_uri() + "?mode=ro", uri=True) as connection:
                paths = connection.execute(
                    "SELECT wallet,artifact FROM source_wallets WHERE complete=1 ORDER BY wallet"
                ).fetchall()
                metadata = dict(connection.execute("SELECT key,value FROM metadata"))
            lower, upper = int(metadata["score_since_ts"]), int(metadata["end_ts"])
            counts = Counter()
            histogram=Counter()
            unit_order={wallet:index for index,(wallet,_) in enumerate(paths,1)}
            source_hashes = []
            series=defaultdict(lambda:[array("q"),array("d"),array("d"),array("q"),array("d")])
            minimum_price=math.inf
            maximum_price=-math.inf
            for index, (wallet,value) in enumerate(paths, 1):
                normalized = value.replace("\\", "/")
                if len(normalized) > 2 and normalized[1:3] == ":/":
                    if "/analysis/" not in normalized:
                        raise ValueError(f"unrecognized historical artifact path: {value}")
                    normalized = "analysis/" + normalized.split("/analysis/", 1)[1]
                    counts["historical_path_prefix_rewrites"] += 1
                path = Path(normalized)
                if not path.is_absolute():
                    path = root / path
                source_hashes.append(sha256_file(path))
                for chunk in iter_chunks(path, "closed_positions"):
                    records = load_condition_records(conditions, {
                        str(row["conditionId"]).lower() for row in chunk if row.get("conditionId")
                    })
                    for row in chunk:
                        counts["raw_positions_seen"] += 1
                        record = records.get(str(row.get("conditionId", "")).lower())
                        if not record or not record["usable_for_simulation"]:
                            continue
                        if record["resolution_ts"] is None or not lower <= record["resolution_ts"] < upper:
                            continue
                        label = str(row.get("outcome", ""))
                        legacy_label = _condition_outcome(record, label)
                        indexed = None
                        try:
                            raw_index = row["outcomeIndex"]
                            slot = int(raw_index)
                            vector = record["outcomes_by_index"]
                            if slot >= 0 and str(slot) == str(raw_index):
                                indexed = float(vector[slot])
                        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
                            counts["index_missing_or_invalid"] += 1
                        old = legacy_label if legacy_label is not None else indexed
                        new = _condition_outcome(record, label, row.get("outcomeIndex"))
                        if old is None:
                            counts["old_join_unusable"] += 1
                            continue
                        counts["old_join_usable_in_score_window"] += 1
                        try:
                            average_price=float(row["avgPrice"])
                            float(row.get("realizedPnl",0) or 0)
                            float(row.get("totalBought",0) or 0)
                        except (KeyError,TypeError,ValueError):
                            counts["score_prices_missing_or_unparseable"] += 1
                        else:
                            if not math.isfinite(average_price):
                                raise ValueError("nonfinite raw scoring price; ranking replay is undefined")
                            minimum_price=min(minimum_price,average_price)
                            maximum_price=max(maximum_price,average_price)
                            histogram[average_price]+=1
                            if not 0 <= average_price <= 1:
                                counts["score_prices_nonfinite_or_out_of_bounds"] += 1
                                counts["score_prices_below_zero"]+=average_price<0
                                counts["score_prices_above_one"]+=average_price>1
                            bounded=min(1.0,max(0.0,average_price))
                            loss=(average_price-old)**2
                            if not math.isfinite(loss):
                                raise ValueError("nonfinite raw scoring loss")
                            columns=series[wallet]
                            columns[0].append(record["resolution_ts"])
                            columns[1].append(loss)
                            columns[2].append((bounded-old)**2)
                            if 0<=average_price<=1:
                                columns[3].append(record["resolution_ts"])
                                columns[4].append(loss)
                        if legacy_label is not None and indexed is not None:
                            counts["label_and_index_available"] += 1
                            counts["label_index_disagreement"] += legacy_label != indexed
                        if new != old:
                            counts["new_guard_changes"] += 1
                if index % 100 == 0 or index == len(paths):
                    logger.info("%s wallets=%d/%d guard_changes=%d",
                                arm, index, len(paths), counts["new_guard_changes"])
            for key in ("new_guard_changes", "label_index_disagreement", "index_missing_or_invalid",
                        "score_prices_missing_or_unparseable","score_prices_nonfinite_or_out_of_bounds"):
                counts.setdefault(key, 0)
            for key in ("score_prices_below_zero","score_prices_above_one"):
                counts.setdefault(key,0)
            if minimum_price==math.inf:
                raise ValueError("frozen study has no numeric scoring inputs")
            with sqlite3.connect(store.as_uri()+"?mode=ro",uri=True) as connection:
                sensitivity=ranking_sensitivity(connection,series,unit_order)
            analysis_input=write_analysis_inputs(
                output_dir/f"scoring_source_inputs_{arm}_20261024.json.gz",
                arm,series,unit_order,histogram,sensitivity["ranking_timestamps"],
            )
            logger.info("%s price_exceptions=%d range=%s clipped_changed_days=%d excluded_changed_days=%d",
                        arm,counts["score_prices_nonfinite_or_out_of_bounds"],
                        [minimum_price,maximum_price],
                        sensitivity["comparisons"]["clip"]["days_changed"],
                        sensitivity["comparisons"]["exclude"]["days_changed"])
            result["arms"][arm] = {
                "source_store_sha256": sha256_file(store),
                "wallets": len(paths),
                "score_window": [lower, upper],
                "ordered_raw_file_hashes_sha256": hashlib.sha256(
                    "\n".join(source_hashes).encode()
                ).hexdigest(),
                "counts": dict(counts),
                "average_price_range":[minimum_price,maximum_price],
                "ranking_sensitivity":sensitivity,
                "analysis_input":analysis_input,
            }
    result["no_scoring_join_changes"] = all(
        row["counts"]["new_guard_changes"] == 0 for row in result["arms"].values()
    )
    result["all_parseable_score_prices_valid"] = all(
        row["counts"]["score_prices_nonfinite_or_out_of_bounds"] == 0
        for row in result["arms"].values()
    )
    result["ranking_sensitivity_verified"]=all(
        row["ranking_sensitivity"]["raw_scoring_multiset_matches_frozen_store"]
        for row in result["arms"].values()
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(args.out.with_suffix(".log"), encoding="utf-8")],
    )
    args.out.write_text(json.dumps({
        "run_status":"in_progress","no_scoring_join_changes":False,
        "ranking_sensitivity_verified":False,
    },indent=2)+"\n",encoding="utf-8")
    result = run(args.data_root.resolve(),args.out.parent.resolve())
    result["run_status"]="complete"
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    logger.info("Scoring guard compatibility=%s", result["no_scoring_join_changes"])
    if not result["all_parseable_score_prices_valid"]:
        logger.warning("Average-position prices leave the probability interval; see the measured ranking sensitivity, not a valid-probability assertion")
    return 0 if result["no_scoring_join_changes"] and result["ranking_sensitivity_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
