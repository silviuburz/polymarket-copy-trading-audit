"""Custodian-only export of retained audit facts and a manifest fragment.

This command never writes the shared input_manifest.json.  The offline reader
does not import or call this adapter.  Original databases are opened immutable
and read-only; only memory temporary tables are used.  No live API/RPC requests
are made.  Run on the custodian VM, not on a reviewer's machine.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import time

from prepare_copy_trading_inputs import Prepare, readonly
from reproduce_copy_trading import canonical, invalid, offline, read_json, sha256, write_json
from copy_trading_repro_audits import (
    COMPONENTS, FOLDERS, PARAMETERS, REFERENCE_FILES, ROLE_SCHEMAS,
    SCORE_COLUMNS, TRADE_COLUMNS, WALLET_COLUMNS, rpc_key,
)

LOG = logging.getLogger("prepare_copy_trading_audits")
STORES = {"historical": "historical_event_store_v2.sqlite",
          "prospective": "oos_event_store_60d_v1.sqlite"}
PANEL_LEDGER_FIELDS = [
    "trade_ts", "entry_ts", "oracle_price_ts", "conditionId", "outcome_side",
    "outcome", "resolution_ts", "follower_mid_price",
]


def ledger_path(prep, arm):
    return prep.source_file(
        prep.source / "analysis/metrics_v2" / FOLDERS[arm] / "complete_wallets_ledger.json.gz",
        arm + " frozen accepted-event primitive observations")


def raw_path(prep, text):
    path = Path(text)
    if not path.is_absolute():
        path = prep.source / path
    # No path guessing or search across unrelated author trees.
    return prep.source_file(path, "captured raw wallet API records for the declared panel")


def quote_reader(prep, roots=None):
    from analysis.studies.d1_rebuild.price_history_client import PriceHistoryClient
    roots = [Path(root).resolve() for root in (roots or [prep.source])]
    if not roots or any(not root.is_dir() for root in roots):
        invalid("explicit frozen quote-cache roots must exist")

    class FrozenCachedQuotes(PriceHistoryClient):
        def __init__(self):
            history = prep.source / "analysis/data/price_history"
            trades = prep.source / "analysis/data/market_trades"
            if not history.is_dir() or not trades.is_dir():
                invalid("explicit original history/trade cache directories are missing")
            super().__init__(cache_dir=str(history), trades_cache_dir=str(trades))
            self.offline = True
            self.response_paths = set()
            self.decoded = {}

        def capture(self, kind, name):
            key = kind, name
            if key not in self.decoded:
                copies = []
                for root in roots:
                    stem = root / "analysis/data" / kind / name
                    selected = Path(str(stem) + ".gz") if Path(str(stem) + ".gz").is_file() else stem
                    if not selected.is_file():
                        continue
                    selected = prep.source_file(selected, "archived exact-token quote response")
                    payload = read_json(selected)
                    if not isinstance(payload, list):
                        invalid("archived quote response is not a list")
                    copies.append((selected, payload))
                if not copies:
                    # Missing input is not an empty provider response.
                    raise FileNotFoundError(f"unrecovered archived quote response: {kind}/{name}")
                if len({hashlib.sha256(canonical(value).encode()).hexdigest() for _, value in copies}) != 1:
                    invalid(f"conflicting explicitly supplied frozen quote copies: {kind}/{name}")
                self.decoded[key] = copies[0][1], [path for path, _ in copies]
            payload, paths = self.decoded[key]
            self.response_paths.update(paths)
            return payload

        def _fetch_window(self, asset, start_ts, end_ts):
            return self.capture("price_history", Path(self._cache_path(asset, start_ts, end_ts)).name)

        def _fetch_trades_for_market(self, market_id):
            return self.capture("market_trades", Path(self._trades_cache_path(market_id)).name)

    return FrozenCachedQuotes()


def export_conditions(prep):
    database = prep.source_file(prep.source / "analysis/data/condition_resolution_map_v2.sqlite",
                                "frozen condition reference fields and nullable schema reason metadata")

    def rows():
        with readonly(database) as db:
            query = """SELECT condition_id,resolution_ts,outcomes_json,outcomes_by_index_json,
                       exclusion_reason,clock_source,usable FROM condition_records ORDER BY condition_id"""
            for cid, stamp, labels_json, vector_json, reason, source, stored_usable in db.execute(query):
                labels, vector = json.loads(labels_json), json.loads(vector_json)
                derived = (stamp is not None and len(vector) == 2 and sorted(vector) == [0., 1.]
                           and len(labels) == 2 and sorted(labels.values()) == [0., 1.])
                # Identity gate against a wrong source map. The original stored
                # usable verdict is discarded, not exported as a measurement.
                if derived != bool(stored_usable):
                    invalid("condition-field derivation disagrees with source eligibility")
                yield {
                    "condition_id": cid, "resolution_ts": stamp, "outcomes": labels,
                    "outcomes_by_index": vector, "stored_exclusion_reason": reason, "clock_source": source,
                }
    prep.lines("source_audits/condition_fields.jsonl.gz", rows(), "audit_conditions")


def export_reference_panel(prep, cache_roots=None, *, full=False):
    import ijson
    from analysis.studies.d1_rebuild.follow_cap_binding_audit import load_trades
    ledger = ledger_path(prep, "prospective")
    frame = [row for row in load_trades(ledger) if row["price_source"] == "oracle_history"]
    sample = random.Random(PARAMETERS["reference_panel_seed"]).sample(
        frame, len(frame) if full else PARAMETERS["reference_panel_size"])
    tape_path = prep.source_file(
        prep.source / "analysis/data/oos_trade_tape_v2/2026-05-23_to_2026-07-21/summary.json",
        "raw-capture wallet-to-artifact index, not an outcome summary")
    index = read_json(tape_path)
    paths = {row["wallet"].lower(): row["artifact"] for row in index["wallets"]}
    selected = defaultdict(list)
    for number, row in enumerate(sample, 1):
        selected[row["leader_wallet"].lower()].append((number, row))
    condition_db = prep.source_file(prep.source / "analysis/data/condition_resolution_map_v2.sqlite", "condition reference")
    rows = []
    client = quote_reader(prep, cache_roots)
    try:
        with readonly(condition_db) as db:
            for wallet, values in sorted(selected.items()):
                path = raw_path(prep, paths[wallet])
                targets = {(int(row["trade_ts"]), row["conditionId"].lower(), row["outcome_side"])
                           for _, row in values}
                sides = {(cid, side) for _, cid, side in targets}
                trades, closes = defaultdict(list), defaultdict(list)
                with gzip.open(path, "rb") as handle:
                    for row in ijson.items(handle, "trades.item", use_float=True):
                        key = (int(row["timestamp"]), str(row["conditionId"]).lower(), row["outcome"])
                        if key in targets:
                            trades[key].append({
                                "timestamp": key[0], "conditionId": key[1], "outcome": key[2],
                                "asset": str(row["asset"]), "side": row["side"], "outcomeIndex": row["outcomeIndex"],
                            })
                with gzip.open(path, "rb") as handle:
                    for row in ijson.items(handle, "closed_positions.item", use_float=True):
                        key = str(row["conditionId"]).lower(), row["outcome"]
                        if key in sides and row["timestamp"] is not None:
                            closes[key].append({"conditionId": key[0], "outcome": key[1], "timestamp": int(row["timestamp"])})
                for number, row in values:
                    key = int(row["trade_ts"]), row["conditionId"].lower(), row["outcome_side"]
                    raw = trades[key]
                    identities = {(item["asset"], item["side"], item["outcomeIndex"]) for item in raw}
                    if len(identities) != 1:
                        invalid("raw reference panel has a missing or ambiguous identity")
                    asset, _, _ = next(iter(identities))
                    record = db.execute(
                        "SELECT resolution_ts,outcomes_by_index_json FROM condition_records WHERE condition_id=?",
                        (key[1],)).fetchone()
                    if record is None:
                        invalid("reference panel lacks the independently frozen condition record")
                    quote = client.get_price_at(asset, int(row["entry_ts"]), condition_id=key[1])
                    if quote is None:
                        invalid("reference panel lacks an archived quote observation")
                    rows.append({
                        "panel_event": number,
                        "ledger": {key: row[key] for key in PANEL_LEDGER_FIELDS},
                        "raw_trades": raw, "closed_positions": closes[(key[1], key[2])],
                        "reference": {"conditionId": key[1], "resolution_ts": record[0],
                                      "outcomes_by_index": json.loads(record[1])},
                        "quote": {"asset": asset, "conditionId": key[1], "target_ts": int(row["entry_ts"]), **quote},
                    })
                LOG.info("Reference-panel raw recovery events=%d/%d", len(rows), len(sample))
    finally:
        client._session.close()
    prep.json("source_audits/raw_reference_full_panel.json.gz" if full else "source_audits/raw_reference_panel.json.gz",
              {"schema_version": 1, "seed": PARAMETERS["reference_panel_seed"],
               "rows": sorted(rows, key=lambda row: row["panel_event"])},
              "audit_reference_full_panel" if full else "audit_reference_panel")


def export_rpc(prep, cache, name, role):
    paths = sorted(cache.glob("*.json"))
    if not paths:
        invalid(f"declared compact public-chain cache is missing/empty: {cache}")

    def rows():
        for path in paths:
            path = prep.source_file(path, "immutable cached public-chain RPC request and response")
            row = read_json(path)
            if not {"method", "params", "result"}.issubset(row):
                invalid("cached RPC lacks the original request or response")
            if path.stem != rpc_key(row["method"], row["params"]):
                invalid("cached RPC request does not match its content-addressed key")
            if row["result"] is None or "error" in row:
                invalid("cached RPC contains a null/error response")
            yield {key: row[key] for key in ("method", "params", "result")}
    prep.lines(name, rows(), role)


def export_chain(prep):
    # These are published minimized source specifications, not result fields.
    # Only references/head declarations are selected. No stored checks, counts,
    # agreement statuses or decoded events are imported into the reader facts.
    source = prep.source_file(prep.public / "analysis/metrics_v2/chain_reference_20261024.json",
                              "published minimized trade-reference specifications and declared chain head")
    report = read_json(source)
    references = [row["reference"] for row in report["checks"]]
    required = {"transaction_hash", "wallet_sha256", "conditionId", "asset", "side",
                "outcome_index", "trade_ts", "resolution_ts", "reference_payouts"}
    if any(set(row) != required for row in references):
        invalid("unexpected fields in published minimized chain-reference specification")
    prep.json("source_audits/chain_sample.json", {
        "schema_version": 1, "head_block": report["reference_head_block"], "references": references,
    }, "audit_chain_sample")
    sample_path = prep.source_file(
        prep.public / "analysis/metrics_v2/candidate_clock_20261025/candidate_clock_reference_sample_20261025.json",
        "published declared condition sample")
    head_path = prep.source_file(
        prep.public / "analysis/metrics_v2/candidate_clock_20261025/candidate_clock_chain_20261025.json",
        "declared condition-chain head (all result fields discarded)")
    sample, head = read_json(sample_path), read_json(head_path)["reference_head_block"]
    required = {"sequence", "group", "conditionId", "resolution_ts", "reference_payouts"}
    if any(set(row) != required for row in sample["sample"]):
        invalid("candidate-chain sample contains a stored verdict")
    prep.json("source_audits/candidate_chain_sample.json", {
        "schema_version": 1, "head_block": head, "references": sample["sample"],
    }, "audit_candidate_chain_sample")
    export_rpc(prep, prep.source / "analysis/validation/chain_reference_cache_20261024",
               "source_audits/chain_rpc.jsonl.gz", "audit_chain_rpc")
    export_rpc(prep, prep.source / "analysis/validation/candidate_clock_chain_cache_20261025",
               "source_audits/candidate_chain_rpc.jsonl.gz", "audit_candidate_chain_rpc")


def export_candidates(prep):
    for arm in FOLDERS:
        source = prep.source_file(prep.source / "analysis/data" / STORES[arm],
                                  arm + " immutable original event and normalized score store")
        with readonly(source) as db:
            window = dict(db.execute("SELECT key,value FROM metadata WHERE key IN ('start_ts','end_ts','score_since_ts')"))
            if set(window) != {"start_ts", "end_ts", "score_since_ts"}:
                invalid("original replay store lacks window declarations")
            wallets = [list(row) for row in db.execute("SELECT " + ",".join(WALLET_COLUMNS) +
                                                       " FROM source_wallets ORDER BY wallet_id")]

            def trades():
                query = """SELECT t.event_id,t.wallet_id,t.ts,t.asset,t.condition_id,t.outcome_side,
                           t.side,t.leader_price,t.leader_size,t.resolution_status,t.resolution_ts,
                           t.outcome,t.clock_source FROM trade_events t JOIN source_wallets w USING(wallet_id)
                           WHERE w.complete=1 ORDER BY t.event_id"""
                for row in db.execute(query):
                    values, status, stamp, payout, clock = list(row[:9]), *row[9:]
                    if status not in (0, 1, 2, 3):
                        invalid("unknown original event-store reference status")
                    reference = None if status == 0 else [stamp, payout, clock]
                    derived = 0 if reference is None else 1 if stamp is None else 2 if payout is None else 3
                    if derived != status:
                        invalid("reference primitives cannot reproduce original event-store status")
                    # The numeric status verdict is explicitly discarded.
                    yield [*values, reference]

            def scores():
                # Numeric per-record score-series observations are the frozen
                # normalized instrument inputs, not ranking/selection verdicts.
                query = """SELECT r.resolution_id,r.wallet_id,r.resolution_ts,r.brier,r.won,r.return_per_dollar
                           FROM resolution_events r JOIN source_wallets w USING(wallet_id)
                           WHERE w.complete=1 ORDER BY r.resolution_id"""
                for row in db.execute(query):
                    yield list(row)

            trade_name = prep.lines(f"source_audits/{arm}_trades.jsonl.gz", trades())
            score_name = prep.lines(f"source_audits/{arm}_scores.jsonl.gz", scores())
        prep.json(f"source_audits/{arm}_candidate_index.json", {
            "schema_version": 1, "arm": arm, "window": {key: int(value) for key, value in window.items()},
            "wallets": wallets, "trades": trade_name, "scores": score_name,
            "event_scope": "All original store rows from complete wallets; original event and resolution identities retained.",
            "wallet_metadata_scope": (
                "Stored per-wallet capture/normalization counters, not recomputed raw-capture census. "
                "The complete indicator is a declared frozen-cohort inclusion attribute."
            ),
        }, "audit_candidate_" + arm)


def recover_delay_events(prep, arm, controlling):
    from analysis.studies.d1_rebuild.wi212_latency_decay_audit import event_key
    source = prep.source_file(prep.source / "analysis/data" / STORES[arm], "original delay event order and token identities")
    events, assets = {}, {}
    with readonly(source) as db:
        db.execute("""CREATE TEMP TABLE wanted_events(
            ts INTEGER,wallet TEXT,condition_id TEXT,outcome_side TEXT,
            PRIMARY KEY(ts,wallet,condition_id,outcome_side)) WITHOUT ROWID""")
        db.executemany("INSERT INTO wanted_events VALUES (?,?,?,?)", sorted(controlling))
        query = """SELECT t.event_id,t.ts,w.wallet,t.asset,t.condition_id,t.outcome_side,t.resolution_ts,t.outcome
                   FROM trade_events t JOIN source_wallets w USING(wallet_id)
                   WHERE EXISTS(SELECT 1 FROM wanted_events q WHERE q.ts=t.ts AND q.wallet=w.wallet
                   AND q.condition_id=t.condition_id AND q.outcome_side=lower(trim(t.outcome_side)))
                   ORDER BY t.event_id"""
        for identity, stamp, wallet, asset, condition, side, resolution, outcome in db.execute(query):
            row = {"trade_ts": stamp, "leader_wallet": wallet.lower(), "conditionId": condition.lower(),
                   "outcome_side": side, "resolution_ts": resolution, "outcome": outcome}
            key = event_key(row)
            if key not in controlling:
                invalid("immutable delay join returned a noncontrolling event")
            if key in events:
                if {key: value for key, value in events[key].items() if key != "source_event_id"} != row or assets[key] != asset:
                    invalid("conflicting duplicate original delay event identity")
                continue
            if any(row[name] != controlling[key][name] for name in ("resolution_ts", "outcome")):
                invalid("delay clock/outcome differs from controlling primitive facts")
            events[key], assets[key] = {"source_event_id": identity, **row}, asset
    if set(events) != set(controlling):
        invalid("could not recover every controlling delay event in original event_id order")
    return events, assets


def export_delays(prep, cache_roots=None):
    from analysis.studies.d1_rebuild.wi212_latency_decay_audit import event_key, load_controlling_events
    source = prep.source_file(prep.source / "analysis/metrics_v2/wi212_latency_decay_audit_60d_ledger.json.gz",
                              "accepted delay price observations (all derived values discarded)")
    captured = read_json(source)
    if captured["delays_seconds"] != PARAMETERS["delays_seconds"]:
        invalid("accepted delay ledger has an incompatible delay grid")
    arms, rejected, failures = {}, {}, []
    client = quote_reader(prep, cache_roots)
    try:
        for arm in FOLDERS:
            controlling = load_controlling_events(ledger_path(prep, arm))
            events, assets = recover_delay_events(prep, arm, controlling)
            observations, one_minute = [], set()
            for row in captured["rows"]:
                if row["arm"] != arm:
                    continue
                key = event_key(row)
                if key not in events:
                    invalid("accepted delay observation does not join to original controlling event")
                if any(row[name] != events[key][name] for name in ("outcome", "resolution_ts")):
                    invalid("accepted delay observation has conflicting event primitives")
                observations.append({
                    "event": list(key), "delay_seconds": row["delay_seconds"],
                    "t": row["oracle_price_ts"], "p": row["follower_mid_price"],
                })
                if row["delay_seconds"] == 60:
                    one_minute.add(key)
            arms[arm] = {"events": list(events.values()), "observations": observations}
            rejected[arm] = []
            wanted = [key for key, row in events.items() if row["trade_ts"] + 60 < row["resolution_ts"]
                      and key not in one_minute]
            for number, key in enumerate(wanted, 1):
                event = events[key]
                client.response_paths.clear()
                try:
                    observation = client.get_price_at(assets[key], event["trade_ts"] + 60, condition_id=event["conditionId"])
                except FileNotFoundError as error:
                    failures.append({"arm": arm, "event": list(key), "error": str(error)})
                    status, quote = "unrecovered", None
                else:
                    status = "empty" if observation is None else "observed"
                    quote = None if observation is None else {
                        "p": observation["p"], "t": observation["t"],
                        "source": "oracle_history" if observation["source"] == "history" else "oracle_trades_fallback",
                    }
                response_hashes = sorted(sha256(path) for path in client.response_paths)
                rejected[arm].append({
                    "event": list(key), "status": status, "quote": quote,
                    "source_response_sha256": response_hashes,
                })
                if number % 100 == 0:
                    LOG.info("One-minute rejected lookup recovery arm=%s lookups=%d/%d", arm, number, len(wanted))
    finally:
        client._session.close()
    prep.json("source_audits/delay_accepted_observations.json.gz",
              {"schema_version": 1, "parameters": PARAMETERS, "arms": arms}, "audit_delay_observations")
    prep.json("source_audits/delay_one_minute_remaining_lookups.json.gz",
              {"schema_version": 1, "delay_seconds": 60, "arms": rejected}, "audit_delay_one_minute_lookups")
    return failures


def prepare_audits(prep, *, sections=None, reference_cache_roots=None, delay_cache_roots=None):
    """Use existing Prepare helpers; return a fragment, never finish its manifest.

    Call once before the parent's Prepare.finish(), or use this file's CLI. All
    declared files live below source_audits/. Files already registered by the
    parent are not included in the returned fragment.
    """
    sections = sections or ["conditions", "reference", "reference_full", "chain", "candidates", "delay"]
    allowed = {"conditions", "reference", "reference_full", "chain", "candidates", "delay"}
    if not set(sections).issubset(allowed) or len(set(sections)) != len(sections):
        invalid("unknown/duplicate source-audit export section")
    begin = len(prep.files)
    failures = []
    producers = {"conditions": export_conditions, "reference": export_reference_panel,
                 "chain": export_chain, "candidates": export_candidates, "delay": export_delays}
    for section in sections:
        started = time.monotonic()
        LOG.info("Begin retained source-audit recovery section=%s", section)
        if section == "reference":
            value = export_reference_panel(prep, reference_cache_roots)
        elif section == "reference_full":
            value = export_reference_panel(prep, reference_cache_roots, full=True)
        elif section == "delay":
            value = export_delays(prep, delay_cache_roots)
        else:
            value = producers[section](prep)
        if section == "delay":
            failures = value
        LOG.info("Completed source-audit recovery section=%s elapsed_seconds=%.6f",
                 section, time.monotonic() - started)
    files = list(prep.files[begin:])
    roles = {row["role"] for row in files if "role" in row}
    return {
        "schema_version": 1, "files": files, "components": COMPONENTS,
        "role_schemas": ROLE_SCHEMAS, "parameters": PARAMETERS, "reference_files": REFERENCE_FILES,
        "available_components": ["source_audits"] if set(ROLE_SCHEMAS).issubset(roles) else [],
        "input_file_count": len(files), "input_total_bytes": sum(row["bytes"] for row in files),
        "adapter_sha256": sha256(Path(__file__)),
        "reader_sha256": sha256(Path(__file__).with_name("copy_trading_repro_audits.py")),
        "source_files": list(prep.sources.values()),
        "unrecovered_one_minute_lookups": failures,
        "boundary": (
            "Explicit external frozen normalized observations. No original author layout or capture "
            "services are required by the reader. Captured normalized score series and cohort attributes "
            "are inputs; raw-score reconstruction and raw recapture are outside this component."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--author-root", type=Path, required=True)
    parser.add_argument("--public-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sections", default="conditions,reference,reference_full,chain,candidates,delay")
    parser.add_argument("--extend-audit-facts", type=Path,
                        help="Hard-link an immutable prior audit fragment into this NEW output, then export only --sections.")
    parser.add_argument("--reference-cache-root", action="append", type=Path,
                        help="Explicit frozen roots containing analysis/data/price_history (repeatable; copies must agree).")
    parser.add_argument("--delay-cache-root", action="append", type=Path,
                        help="Explicit frozen roots for rejected one-minute lookups, with the same layout.")
    args = parser.parse_args(argv)
    prep = Prepare(args.author_root, args.public_root, args.out)
    if args.extend_audit_facts:
        from copy_trading_repro_audits import FragmentBundle
        previous = FragmentBundle(args.extend_audit_facts)
        prep.source_file(previous.root / "audit_manifest_fragment.json", "previous immutable normalized audit facts")
        for record in previous.files.values():
            path = prep.output / record["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(previous.declared(record["path"]), path)
            prep.register(path, record.get("role"), record.get("schema"))
    with offline():
        fragment = prepare_audits(prep, sections=args.sections.split(","),
                                  reference_cache_roots=args.reference_cache_root,
                                  delay_cache_roots=args.delay_cache_root)
    # prepare_audits returns only the files it added when embedded in the
    # parent's preparer. This standalone extension must enumerate its entire
    # new corpus, including the hard-linked prior immutable facts.
    fragment["files"] = prep.files
    fragment["input_file_count"] = len(prep.files)
    fragment["input_total_bytes"] = sum(row["bytes"] for row in prep.files)
    roles = {row["role"] for row in prep.files if "role" in row}
    fragment["available_components"] = ["source_audits"] if set(ROLE_SCHEMAS).issubset(roles) else []
    # Recheck original hashes after recovery, not just at initial read.
    for record in prep.sources.values():
        path = Path(record["path"])
        if path.stat().st_size != record["bytes"] or sha256(path) != record["sha256"]:
            invalid(f"frozen original source changed during audit export: {path}")
    path = prep.output / "audit_manifest_fragment.json"
    write_json(path, {**fragment, "command": __import__("sys").argv})
    path.chmod(0o444)
    LOG.info("Audit facts frozen files=%d bytes=%d fragment_sha256=%s",
             fragment["input_file_count"], fragment["input_total_bytes"], sha256(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
