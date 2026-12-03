"""Custodian-only export of portable clock facts; no live collection.

The inputs are the proven recovered A1/A2 per-record exports and the frozen
prospective event store. Final investigation summaries are never read. The
returned fragment is composed into a bundle by the parent preparation tool.
"""
from __future__ import annotations

import argparse
import copy
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from reproduce_copy_trading import invalid, json_lines, read_json, sha256, write_json
from prepare_copy_trading_inputs import Prepare, readonly
from copy_trading_repro_clocks import (
    COMPONENTS, FILE_SCHEMAS, PARAMETERS, POLICIES, REFERENCE_FILES, TRADE_COLUMNS,
    DAY, load_calendar, load_scores, load_trade_union, load_units, needs_backfill,
    potential_lookup, quote_admissible, rank_days, validate_quote,
)


def _copy_fact(prep, source, name, role=None, schema=None):
    source = prep.source_file(Path(source), "recovered primitive clock facts")
    target = prep.output / name
    target.parent.mkdir(parents=True, exist_ok=True)
    # register() changes permissions: do not hard-link an original custodian
    # file, since that would also change the original inode's permissions.
    shutil.copyfile(source, target)
    return prep.register(target, role, schema)


def _quote_updates(prep, base, backfilled):
    seen = 0
    for sequence, row in enumerate(json_lines(backfilled), 1):
        seen += 1
        if sequence > len(base["candidates"]):
            invalid("A1 recovered candidate export has additional source records")
        original = base["candidates"][sequence - 1]
        if ({key: value for key, value in row.items() if key != "quote"}
                != {key: value for key, value in original.items() if key != "quote"}):
            invalid("A1 recovered export changed candidate/reference facts, not just quotes")
        validate_quote(row.get("quote"))
        if needs_backfill(original):
            yield {
                "sequence": original["sequence"], "store_event_id": original["store_event_id"],
                "event_key_sha256": original["event_key_sha256"], "quote": row["quote"],
            }
        elif row["quote"] != original["quote"]:
            invalid("A1 changed a quote outside the recovered backfill schedule")
    if seen != len(base["candidates"]):
        invalid("A1 recovered export omitted source candidates")


def _wallet_export_row(row, addresses):
    required = {
        "event_id", "ranking_ts", "trade_ts", "entry_ts", "wallet", "asset", "conditionId",
        "outcome_side", "store_status", "common_res_ts", "wallet_close_ts", "outcome",
    }
    if set(row) != required:
        invalid("recovered A2 candidate export has missing/derived/unknown fields")
    if row["wallet"] not in addresses or row["entry_ts"] != row["trade_ts"] + PARAMETERS["delay_seconds"]:
        invalid("recovered A2 candidate has an unknown wallet or wrong target")
    return {
        key: row[key] for key in TRADE_COLUMNS if key not in ("unit",)
    } | {"unit": addresses[row["wallet"]]}


def _base_trade(row):
    if row["side"] != "BUY":
        invalid("original common-ranked candidate is not a BUY")
    return {
        "event_id": row["store_event_id"], "trade_ts": row["trade_ts"],
        "ranking_ts": row["ranking_ts"], "unit": row["leader_unit"],
        "asset": row["asset"], "conditionId": row["conditionId"], "outcome_side": row["outcome_side"],
        "store_status": row["store_status"], "common_res_ts": row["store_resolution_ts"],
        "wallet_close_ts": row["wallet_close_ts"], "outcome": row["store_outcome"],
    }


def _source_trade_union(db, wanted, supported, calendar):
    """Read the actual supported BUY tape, and reconcile every event identity."""
    db.execute("""CREATE TEMP TABLE clock_supported(
        unit INTEGER,day INTEGER,rank_ts INTEGER,PRIMARY KEY(unit,day)) WITHOUT ROWID""")
    db.executemany("INSERT INTO clock_supported VALUES (?,?,?)",
                   ((unit, day, calendar[day]) for day, unit in sorted(supported)))
    actual = set()
    cursor = db.execute("""
        SELECT t.event_id,t.ts,t.wallet_id,t.asset,t.condition_id,t.outcome_side,
               t.resolution_status,t.resolution_ts,t.outcome
        FROM trade_events t JOIN source_wallets w USING(wallet_id)
        JOIN clock_supported s ON s.unit=t.wallet_id AND s.day=CAST(t.ts/86400 AS INTEGER)
        WHERE w.complete=1 AND t.side='BUY' AND t.ts>=s.rank_ts
        ORDER BY t.ts,t.event_id""")
    for event, stamp, unit, asset, condition, label, status, end, payout in cursor:
        if event not in wanted:
            invalid("recomputed clock selection discovers a BUY missing from recovered candidate exports")
        source = wanted[event]
        observed = {
            "event_id": event, "trade_ts": stamp, "unit": unit, "asset": asset,
            "conditionId": condition, "outcome_side": label, "store_status": status,
            "common_res_ts": end, "outcome": payout, "ranking_ts": calendar[stamp // DAY],
            "wallet_close_ts": source["wallet_close_ts"],
        }
        if observed != source or event in actual:
            invalid("source event-store BUY does not match recovered candidate identity/clock/payout")
        actual.add(event)
        yield [observed[field] for field in TRADE_COLUMNS]
    if actual != set(wanted):
        invalid("some recovered candidates are absent from recomputed supported BUY slots")


def _case_quote_calls(candidates, observed_calls):
    """Assign the captured call tape to its original two independent cap paths."""
    iterator = iter(observed_calls)
    for policy, clock in POLICIES:
        seen, ordinal = set(), 0
        for row in candidates:
            key = row["unit"], row["conditionId"], row["outcome_side"]
            if key in seen or not potential_lookup(row, clock):
                continue
            observation = next(iterator, None)
            if observation is None:
                invalid("recovered A2 quote-call export is incomplete")
            if (observation.get("asset") != row["asset"]
                    or observation.get("conditionId") != row["conditionId"]
                    or observation.get("target") != row["trade_ts"] + PARAMETERS["delay_seconds"]):
                invalid("recovered A2 quote-call order does not match the candidate/cap path")
            quote = validate_quote(observation.get("result"))
            ordinal += 1
            yield {
                "policy": policy, "ordinal": ordinal, "event_id": row["event_id"],
                "asset": row["asset"], "conditionId": row["conditionId"],
                "target": observation["target"], "quote": quote,
            }
            if quote_admissible(row, clock, quote):
                seen.add(key)
    if next(iterator, None) is not None:
        invalid("recovered A2 quote-call export has unexplained additional calls")


def prepare_clocks(prep, *, candidate_facts, backfilled_candidates, wallet_exports,
                   event_store, recovered_source_root=None):
    """Write only new clocks files; return a file/role/hash/contract fragment.

    `candidate_facts` is the same shared lower-level role used by `candidate`.
    No old bundle, operational logs, source-validation tree or final summary
    is copied. The parent must reconcile `shared_inputs` when composing.
    """
    file_start = len(prep.files)
    source_start = set(prep.sources)
    base_path = prep.source_file(Path(candidate_facts), "original normalized candidate/reference facts")
    after_path = prep.source_file(Path(backfilled_candidates), "proven A1 per-candidate quote observations")
    store = prep.source_file(Path(event_store), "frozen common-clock scores, day clocks and BUY identities")
    exports = Path(wallet_exports)
    base = read_json(base_path)
    if base.get("schema_version") != 1 or not base.get("candidates") or "frozen_selection" not in base:
        invalid("incompatible original candidate-fact schema")
    a1_path = prep.lines(
        "clocks/a1_quote_updates.jsonl.gz", _quote_updates(prep, base, after_path),
        "clock_backfill_quotes")
    if recovered_source_root is not None:
        for name in ("event-2246.py", "event-2259.py", "event-2269.py"):
            prep.source_file(Path(recovered_source_root) / name, "recovered original clock producer provenance")
    unit_file = _copy_fact(prep, exports / "A2_wallet_units.json",
                           "clocks/a2_units.json", schema="clock_units_v1")
    wallet_file = _copy_fact(prep, exports / "A2_wallet_scoring_facts.jsonl.gz",
                             "clocks/a2_wallet_scores.jsonl.gz", schema="clock_score_series_v1")
    proven_path = prep.source_file(exports / "A2_wallet_candidates.jsonl.gz",
                                   "proven wallet-ranked candidate primitive facts")
    calls_path = prep.source_file(exports / "observed_quote_lookups.jsonl.gz",
                                  "proven original A2 quote-call observations, both policy paths")
    units = load_units(prep.output / unit_file)
    addresses = {wallet: unit for unit, wallet in units.items()}
    proven = [_wallet_export_row(row, addresses) for row in json_lines(proven_path)]
    if not proven:
        invalid("empty recovered wallet candidate export")
    wanted = {}
    common_order = []
    for row in base["candidates"]:
        item = _base_trade(row)
        if item["event_id"] in wanted:
            invalid("duplicate common candidate identity")
        wanted[item["event_id"]] = item
        common_order.append(item["event_id"])
    wallet_order = []
    for item in proven:
        event = item["event_id"]
        if event in wallet_order:
            invalid("duplicate wallet candidate identity")
        if event in wanted and wanted[event] != item:
            invalid("common/wallet candidate exports disagree on shared primitive facts")
        wanted[event] = item
        wallet_order.append(event)
    with readonly(store) as db:
        metadata = dict(db.execute("SELECT key,value FROM metadata"))
        window = {field: int(metadata[field]) for field in ("start_ts", "end_ts", "score_since_ts")}
        roster = list(db.execute("SELECT wallet_id,wallet FROM source_wallets WHERE complete=1 ORDER BY wallet"))
        if roster != list(units.items()):
            invalid("recovered A2 unit roster differs from the frozen complete-wallet roster/order")
        common_file = prep.lines("clocks/a2_common_scores.jsonl.gz", db.execute("""
            SELECT r.resolution_ts,r.wallet_id,r.brier
            FROM resolution_events r JOIN source_wallets w USING(wallet_id)
            WHERE w.complete=1 ORDER BY r.resolution_ts,r.resolution_id"""))
        calendar_file = prep.lines("clocks/a2_calendar.jsonl.gz", db.execute("""
            SELECT CAST(t.ts/86400 AS INTEGER),MIN(t.ts)
            FROM trade_events t JOIN source_wallets w USING(wallet_id)
            WHERE w.complete=1 GROUP BY CAST(t.ts/86400 AS INTEGER)
            ORDER BY CAST(t.ts/86400 AS INTEGER)"""))
        calendar = load_calendar(prep.output / calendar_file, window)
        common = load_scores(prep.output / common_file, units, window)
        wallet = load_scores(prep.output / wallet_file, units, window)
        daily = rank_days(common, wallet, units, calendar)
        support = {(row["day"], unit) for row in daily
                   for field in ("common_units", "wallet_units") for unit in row[field]}
        support_file = prep.lines("clocks/a2_supported_slots.jsonl.gz", sorted(support))
        trade_file = prep.lines(
            "clocks/a2_trade_union.jsonl.gz", _source_trade_union(db, wanted, support, dict(calendar)))
    trades = load_trade_union(prep.output / trade_file, units, dict(calendar), window, support)
    common_slots = {(row["day"], unit) for row in daily for unit in row["common_units"]}
    wallet_slots = {(row["day"], unit) for row in daily for unit in row["wallet_units"]}
    derived_common = [row["event_id"] for row in trades
                      if (row["trade_ts"] // DAY, row["unit"]) in common_slots]
    derived_wallet = [row for row in trades
                      if (row["trade_ts"] // DAY, row["unit"]) in wallet_slots]
    if derived_common != common_order or [row["event_id"] for row in derived_wallet] != wallet_order:
        invalid("recomputed ranking/candidate order differs from recovered primitive exports")
    quote_file = prep.lines("clocks/a2_policy_quote_calls.jsonl.gz",
                            _case_quote_calls(derived_wallet, json_lines(calls_path)))
    prep.json("clocks/a2_index.json", {
        "schema_version": 1, "parameters": PARAMETERS, "window": window,
        "units": unit_file, "common_scores": common_file, "wallet_scores": wallet_file,
        "calendar": calendar_file, "trades": trade_file, "supported_slots": support_file,
        "quotes": quote_file,
    }, "wallet_clock_inputs", "wallet_clock_inputs_v1")
    # Original inputs are never made writable; verify they did not move.
    sources = [value for key, value in prep.sources.items() if key not in source_start]
    for record in sources:
        path = Path(record["path"])
        if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
            invalid(f"clock custodian source changed during export: {path.name}")
    return {
        "schema_version": 1, "kind": "copy-trading-clocks-input-fragment",
        "components": COMPONENTS, "file_schemas": FILE_SCHEMAS,
        "reference_files": REFERENCE_FILES,
        "files": prep.files[file_start:],
        "shared_inputs": {
            "candidate_facts": {"bytes": base_path.stat().st_size, "sha256": sha256(base_path)},
        },
        "sources": sources, "producer_sha256": sha256(Path(__file__)),
        "adapter_sha256": sha256(ROOT / "tools/copy_trading_repro_clocks.py"),
        "scope": "Normalized fixed-plan observations only; no final investigation summary or raw API collection is a computational input.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--author-root", type=Path, required=True)
    parser.add_argument("--candidate-facts", type=Path, required=True)
    parser.add_argument("--backfilled-candidates", type=Path, required=True)
    parser.add_argument("--wallet-exports", type=Path, required=True)
    parser.add_argument("--event-store", type=Path, required=True)
    parser.add_argument("--recovered-source-root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    prep = Prepare(args.author_root, ROOT, args.out)
    fragment = prepare_clocks(
        prep, candidate_facts=args.candidate_facts, backfilled_candidates=args.backfilled_candidates,
        wallet_exports=args.wallet_exports, event_store=args.event_store,
        recovered_source_root=args.recovered_source_root)
    fragment["command"] = sys.argv
    path = prep.output / "CLOCKS_INPUT_FRAGMENT.json"
    write_json(path, fragment)
    path.chmod(0o444)
    print(f"clock fragment files={len(fragment['files'])} sha256={sha256(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
