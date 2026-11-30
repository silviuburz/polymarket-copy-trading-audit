"""Independently reproduce source-price counts and leader-set diagnostics."""
from __future__ import annotations

import argparse
from array import array
from bisect import bisect_left
import gzip
import hashlib
import json
import math
from datetime import datetime,timezone
from pathlib import Path

import ijson

ROOT=Path(__file__).resolve().parents[1]


def read_item(path: Path,prefix: str):
    with gzip.open(path,"rb") as handle:
        return next(ijson.items(handle,prefix,use_float=True))


def rank(units: dict,timestamp: int,mode: str) -> list[int]:
    ranked=[]
    for unit,columns in units.items():
        time_column=columns[3] if mode=="exclude" else columns[0]
        loss_column=columns[4] if mode=="exclude" else columns[2] if mode=="clip" else columns[1]
        left=bisect_left(time_column,timestamp-90*86400)
        right=bisect_left(time_column,timestamp)
        if right-left>=10:
            ranked.append((sum(loss_column[left:right])/(right-left),unit))
    ranked.sort()
    return [unit for _,unit in ranked[:10]]


def verify(root: Path) -> dict:
    metrics=root/"analysis/metrics_v2"
    source=metrics/"scoring_source_semantics_20261024.json"
    report=json.loads(source.read_text(encoding="utf-8"))
    checks=[]
    inputs={}

    def check(label,actual,expected):
        checks.append({"label":label,"actual":actual,"expected":expected,"passed":actual==expected})

    for arm,reference in report["arms"].items():
        path=metrics/reference["analysis_input"]["file"]
        if read_item(path,"schema_version")!=1 or read_item(path,"arm")!=arm or read_item(path,"columns")!=[
            "timestamps","raw_losses","clipped_losses","valid_timestamps","valid_losses"
        ]:
            raise ValueError("unsupported scoring-input schema")
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        inputs[path.relative_to(root).as_posix()]=digest
        check(f"{arm}.input_hash",digest,reference["analysis_input"]["sha256"])
        histogram=read_item(path,"price_histogram")
        counts=reference["counts"]
        check(f"{arm}.price_count",sum(row[1] for row in histogram),counts["old_join_usable_in_score_window"])
        check(f"{arm}.negative_prices",sum(n for price,n in histogram if price<0),counts["score_prices_below_zero"])
        check(f"{arm}.above_one",sum(n for price,n in histogram if price>1),counts["score_prices_above_one"])
        check(f"{arm}.minimum_price",min(row[0] for row in histogram),reference["average_price_range"][0])
        check(f"{arm}.maximum_price",max(row[0] for row in histogram),reference["average_price_range"][1])
        units={}
        with gzip.open(path,"rb") as handle:
            for item in ijson.items(handle,"units.item",use_float=True):
                unit=item["unit"]
                if not isinstance(unit,int) or unit<=0 or unit in units or len(item["values"])!=5:
                    raise ValueError("invalid or duplicate numeric scoring unit")
                columns=tuple(array("q" if index in (0,3) else "d",values)
                              for index,values in enumerate(item["values"]))
                if len(columns[0])!=len(columns[1]) or len(columns[0])!=len(columns[2]) or len(columns[3])!=len(columns[4]):
                    raise ValueError("scoring column lengths differ")
                if any(a>b for index in (0,3) for a,b in zip(columns[index],columns[index][1:])):
                    raise ValueError("scoring timestamps are not ordered")
                if any(not math.isfinite(value) or value<0 for index in (1,2,4) for value in columns[index]):
                    raise ValueError("invalid scoring loss")
                if any(value>1 for index in (2,4) for value in columns[index]):
                    raise ValueError("bounded-price loss exceeds binary unit bound")
                units[unit]=columns
        sensitivity=reference["ranking_sensitivity"]
        check(f"{arm}.scoring_rows",sum(len(value[0]) for value in units.values()),sensitivity["scoring_rows_reconciled"])
        times=read_item(path,"ranking_times")
        check(f"{arm}.ranking_dates",len(times),sensitivity["ranking_times"])
        summaries={mode:{"days_changed":0,"rank_order_changed":0,"days_with_leaders":0,
                         "overlaps":[],"fingerprint_mismatches":0}
                   for mode in ("clip","exclude")}
        expected={mode:{row["ranking_ts"]:row for row in comparison["daily"]}
                  for mode,comparison in sensitivity["comparisons"].items()}
        for timestamp in times:
            raw=rank(units,timestamp,"raw")
            raw_hash=hashlib.sha256(json.dumps(raw).encode()).hexdigest()
            for mode,summary in summaries.items():
                alternative=rank(units,timestamp,mode)
                union=set(raw)|set(alternative)
                if not union:
                    continue
                overlap=len(set(raw)&set(alternative))/len(union)
                summary["days_with_leaders"]+=1
                summary["days_changed"]+=set(raw)!=set(alternative)
                summary["rank_order_changed"]+=raw!=alternative
                summary["overlaps"].append(overlap)
                target=expected[mode][timestamp]
                alternative_hash=hashlib.sha256(json.dumps(alternative).encode()).hexdigest()
                summary["fingerprint_mismatches"]+=(
                    raw_hash!=target["raw_selection_sha256"] or
                    alternative_hash!=target["alternative_selection_sha256"] or overlap!=target["jaccard"]
                )
        for mode,summary in summaries.items():
            target=sensitivity["comparisons"][mode]
            for field in ("days_with_leaders","days_changed","rank_order_changed"):
                check(f"{arm}.{mode}.{field}",summary[field],target[field])
            check(f"{arm}.{mode}.daily_selections",summary["fingerprint_mismatches"],0)
    return {
        "schema_version":1,"generated_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "producer_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "source_report_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),
        "scope":"Independent calculations from numeric-only derived score inputs, not raw API recapture.",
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
    print(f"independent scoring checks={result['n_checks']} failures={result['n_failures']}")
    for row in result["checks"]:
        if not row["passed"]:print(json.dumps(row))
    return 1 if result["n_failures"] else 0


if __name__=="__main__":
    raise SystemExit(main())
