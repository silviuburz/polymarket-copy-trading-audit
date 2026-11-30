"""Offline retained source audits over explicitly frozen normalized facts.

No author layout, SQLite store, API cache, network, or recorded final verdict is
an input to these runners.  Custodian recovery is a separate command in
prepare_copy_trading_audits.py.  Prices use probability units, time uses integer
Unix seconds, and returns use percentage points.  The original public producers
remain the estimators; adapters below validate and project their inputs.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import time

from reproduce_copy_trading import (
    InputContractError, canonical, invalid, json_lines, offline, read_json,
    sha256, write_json,
)

LOG = logging.getLogger("copy_trading_reproduction")
SCHEMA_VERSION = 1
FOLDERS = {"historical": "historical_condition_map_sqlite",
           "prospective": "oos_condition_map_sqlite_60d"}
PARAMETERS = {
    "reference_panel_seed": 20261024, "reference_panel_size": 100,
    "delay_bootstrap_draws": 10000, "delay_bootstrap_seed": 20260717,
    "delays_seconds": [60, 300, 900, 1800, 3600],
    "premium": .01, "headline_delay_seconds": 3600,
}
ROLE_SCHEMAS = {
    "audit_conditions": {
        "format": "jsonl.gz",
        "row": ["condition_id", "resolution_ts", "outcomes", "outcomes_by_index",
                "stored_exclusion_reason", "clock_source"],
        "scope": "One row per frozen condition record; no stored usable verdict.",
    },
    "audit_reference_panel": {
        "format": "json", "fields": ["schema_version", "seed", "rows"],
        "row": ["panel_event", "ledger", "raw_trades", "closed_positions", "reference", "quote"],
        "scope": "Separately retained raw, reference, ledger and exact-token quote primitives.",
    },
    "audit_reference_full_panel": {
        "format": "json", "fields": ["schema_version", "seed", "rows"],
        "row": ["panel_event", "ledger", "raw_trades", "closed_positions", "reference", "quote"],
        "scope": "Every direct-history prospective accepted event, independently joined to raw records, reference and quote.",
    },
    "audit_chain_sample": {
        "format": "json", "fields": ["schema_version", "head_block", "references"],
        "scope": "Declared deterministic trade sample and minimized raw reference specifications, not checks.",
    },
    "audit_chain_rpc": {
        "format": "jsonl.gz", "row": ["method", "params", "result"],
        "scope": "Immutable cached public JSON-RPC responses; every requested lookup must exist.",
    },
    "audit_candidate_chain_sample": {
        "format": "json", "fields": ["schema_version", "head_block", "references"],
        "scope": "Declared condition sample; no stored chain status or agreement verdict.",
    },
    "audit_candidate_chain_rpc": {
        "format": "jsonl.gz", "row": ["method", "params", "result"],
        "scope": "Immutable cached public JSON-RPC responses, separate provenance from API references.",
    },
    "audit_candidate_historical": {
        "format": "json", "fields": ["schema_version", "arm", "window", "wallets", "trades", "scores"],
        "scope": "Index of normalized original event/score tapes; source-wallet counters are explicitly stored metadata.",
    },
    "audit_candidate_prospective": {
        "format": "json", "fields": ["schema_version", "arm", "window", "wallets", "trades", "scores"],
        "scope": "As above. Full included-wallet event tape, not just accepted or selected events.",
    },
    "audit_delay_observations": {
        "format": "json",
        "fields": ["schema_version", "parameters", "arms"],
        "scope": (
            "Accepted delay quote observations plus explicit original event_id order. "
            "No returns, fills, lags, inclusion flags or common-support verdicts."
        ),
    },
    "audit_delay_one_minute_lookups": {
        "format": "json",
        "fields": ["schema_version", "delay_seconds", "arms"],
        "scope": (
            "Each remaining pre-resolution one-minute event lookup is observed, explicitly empty, "
            "or explicitly unrecovered; unrecovered inputs never count as empty observations."
        ),
    },
}
COMPONENTS = {
    "source_audits": {
        "dependencies": ["primary", "candidate"],
        "required_roles": list(ROLE_SCHEMAS),
        "scope": (
            "Offline condition-field exclusion accounting, raw/reference panel, cached public-chain "
            "sample checks, original candidate/cap first exits conditional on the complete frozen "
            "accepted-event price store, fixed-event delay and separate condition/week dependence. "
            "Not raw recapture, executable quotes, first feed availability or universal validation."
        ),
    },
}
REFERENCE_FILES = [
    "condition_legacy_exclusion_audit.json", "condition_resolution_map_v2_summary.json",
    "protocol_validation_20261024.json", "protocol_full_panel_20261024.json",
    "follow_cap_binding_audit_20260726.json",
    "chain_reference_20261024.json",
    "candidate_clock_20261025/candidate_clock_chain_20261025.json",
    "wi212_latency_decay_audit_60d.json",
    "leader_price_floor_delay_60d_20261119.json",
]
WALLET_COLUMNS = [
    "wallet_id", "wallet", "complete", "n_trades", "n_closed_positions",
    "positions_seen", "positions_usable", "positions_missing_condition",
    "positions_missing_clock", "positions_missing_outcome",
]
TRADE_COLUMNS = [
    "event_id", "wallet_id", "ts", "asset", "condition_id", "outcome_side",
    "side", "leader_price", "leader_size", "reference",
]
SCORE_COLUMNS = ["resolution_id", "wallet_id", "resolution_ts", "brier", "won", "return_per_dollar"]


def fields(row, required, label, *, exact=False):
    if not isinstance(row, dict) or not set(required).issubset(row):
        invalid(f"{label}: missing required primitive field")
    if exact and set(row) != set(required):
        invalid(f"{label}: unknown fields or stored derived verdicts")
    return row


def finite(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        invalid(f"{label}: expected finite JSON number")
    return value


def integer(value, label, *, minimum=0):
    if type(value) is not int or value < minimum:
        invalid(f"{label}: expected integer >= {minimum}")
    return value


def document(path, required):
    result = read_json(path)
    fields(result, ["schema_version", *required], str(path))
    if result["schema_version"] != SCHEMA_VERSION:
        invalid(f"unsupported source-audit schema: {path}")
    return result


def condition_accounting(rows):
    from analysis.studies.d1_rebuild.condition_legacy_exclusion_audit import classify_row
    named, legacy, clocks = Counter(), Counter(), Counter()
    total, usable, prior = 0, 0, None
    for row in rows:
        fields(row, ROLE_SCHEMAS["audit_conditions"]["row"], "condition", exact=True)
        cid = row["condition_id"]
        if not isinstance(cid, str) or (prior is not None and cid <= prior):
            invalid("condition facts must have unique, increasing identifiers")
        prior = cid
        ts, labels, vector = row["resolution_ts"], row["outcomes"], row["outcomes_by_index"]
        if ts is not None:
            integer(ts, "condition resolution_ts", minimum=1)
        if not isinstance(labels, dict) or not isinstance(vector, list):
            invalid("condition labels/vector have incompatible types")
        if any(not isinstance(key, str) or not key for key in labels):
            invalid("invalid condition label")
        for value in [*labels.values(), *vector]:
            finite(value, "condition payout")
        # Fail closed for unsupported, nonempty vectors, rather than guessing
        # how a new schema should classify them.
        if vector and (len(vector) != 2 or sorted(vector) != [0., 1.]):
            invalid("unrecognized nonbinary condition payout vector")
        if labels and (len(labels) != 2 or sorted(labels.values()) != [0., 1.]):
            invalid("unrecognized condition outcome-label map")
        reason = (
            "missing common condition-resolution timestamp" if ts is None else
            "missing one-hot binary outcome vector" if not vector else
            "missing unambiguous outcome labels by index" if not labels else None
        )
        stored = row["stored_exclusion_reason"]
        if stored is not None and stored != reason:
            invalid("stored condition reason disagrees with independently classified fields")
        total += 1
        usable += reason is None
        clocks[str(row["clock_source"])] += 1
        if reason is not None:
            if stored is None:
                # The public classifier describes the compact legacy schema.
                legacy[classify_row(ts, canonical(vector))] += 1
            else:
                named[reason] += 1
    if not total:
        invalid("empty condition corpus")
    combined = named + legacy
    return {
        "records": total, "usable_records": usable, "unusable_records": total - usable,
        "named_current_schema_exclusions": dict(sorted(named.items())),
        "legacy_null_reason_records": sum(legacy.values()),
        "legacy_field_classification": dict(sorted(legacy.items())),
        "combined_exclusion_accounting": dict(sorted(combined.items())),
        "accounting_complete": sum(combined.values()) == total - usable,
        "eligibility_changed": False,
        "scope": "Eligibility is re-derived from frozen fields; named/legacy status uses nullable stored reason metadata.",
    }, {"clock_sources": dict(sorted(clocks.items()))}


def reference_panel(facts):
    fields(facts, ["seed", "rows"], "reference panel")
    checks = []
    for row in facts["rows"]:
        fields(row, ROLE_SCHEMAS["audit_reference_panel"]["row"], "reference panel row", exact=True)
        ledger, ref, quote = row["ledger"], row["reference"], row["quote"]
        fields(ledger, ["trade_ts", "entry_ts", "oracle_price_ts", "conditionId",
                        "outcome_side", "outcome", "resolution_ts", "follower_mid_price"], "panel ledger", exact=True)
        fields(ref, ["conditionId", "resolution_ts", "outcomes_by_index"], "panel reference", exact=True)
        fields(quote, ["asset", "conditionId", "target_ts", "t", "p", "source"], "panel quote", exact=True)
        integer(quote["t"], "cached quote timestamp")
        integer(quote["target_ts"], "cached quote target")
        integer(ledger["trade_ts"], "panel trade timestamp")
        integer(ledger["resolution_ts"], "panel ledger resolution")
        if finite(ledger["outcome"], "panel ledger payout") not in (0, 1):
            invalid("nonbinary panel ledger payout")
        identities = set()
        for raw in row["raw_trades"]:
            fields(raw, ["timestamp", "conditionId", "outcome", "asset", "side", "outcomeIndex"],
                   "panel raw trade", exact=True)
            if (raw["timestamp"], raw["conditionId"], raw["outcome"]) != (
                    ledger["trade_ts"], ledger["conditionId"], ledger["outcome_side"]):
                invalid("raw/reference panel trade identity does not join to ledger identity")
            identities.add((raw["asset"], raw["side"], raw["outcomeIndex"]))
        if len(identities) != 1 or ref["conditionId"] != ledger["conditionId"]:
            invalid("missing/ambiguous raw identity or wrong reference condition")
        asset, side, index = next(iter(identities))
        integer(index, "raw outcome index")
        if index not in (0, 1) or sorted(ref["outcomes_by_index"]) != [0., 1.]:
            invalid("reference panel requires binary indexed payouts")
        closes = set()
        for close in row["closed_positions"]:
            fields(close, ["conditionId", "outcome", "timestamp"], "panel close", exact=True)
            if (close["conditionId"], close["outcome"]) != (ledger["conditionId"], ledger["outcome_side"]):
                invalid("closed-position panel identity does not join")
            closes.add(integer(close["timestamp"], "wallet close timestamp"))
        wallet_clock = next(iter(closes)) if len(closes) == 1 else None
        observed, entry, resolution = (
            integer(ledger["oracle_price_ts"], "ledger observation"),
            integer(ledger["entry_ts"], "ledger entry"),
            integer(ref["resolution_ts"], "reference resolution"),
        )
        cached_price = finite(quote["p"], "cached quote price")
        ledger_price = finite(ledger["follower_mid_price"], "ledger quote price")
        exact = (
            (quote["asset"], quote["conditionId"], quote["target_ts"]) ==
            (asset, ledger["conditionId"], entry)
            and quote["source"] == "history" and quote["t"] == observed
            and abs(cached_price - ledger_price) <= .0000005
        )
        checks.append({
            "panel_event": row["panel_event"], "raw_buy": side == "BUY",
            "indexed_payoff_matches": ref["outcomes_by_index"][index] == ledger["outcome"],
            "common_clock_matches": resolution == ledger["resolution_ts"],
            "exact_token_quote_matches": exact,
            "common_clock_admissible": entry <= observed < resolution,
            "wallet_clock_unique": wallet_clock is not None,
            "wallet_clock_admissible": entry <= observed < wallet_clock if wallet_clock is not None else None,
            "evidence": {
                "raw_side": side, "raw_outcome_index": index,
                "reference_payouts": ref["outcomes_by_index"], "ledger_outcome": ledger["outcome"],
                "common_resolution_ts": resolution, "ledger_resolution_ts": ledger["resolution_ts"],
                "wallet_close_ts": wallet_clock, "target_ts": entry,
                "cached_observation_ts": quote["t"], "ledger_observation_ts": observed,
                "cached_price": cached_price, "ledger_price": ledger_price, "cached_source": quote["source"],
                "raw_asset_sha256": hashlib.sha256(asset.encode()).hexdigest(),
            },
        })
    if not checks or sorted(row["panel_event"] for row in checks) != list(range(1, len(checks) + 1)):
        invalid("reference panel sequence is empty, duplicate or incomplete")
    measured = ("raw_buy", "indexed_payoff_matches", "common_clock_matches",
                "exact_token_quote_matches", "common_clock_admissible")
    return {
        "sample_size": len(checks), "seed": facts["seed"],
        "matches": {key: sum(row[key] for row in checks) for key in measured},
        "wallet_clock_unique": sum(row["wallet_clock_unique"] for row in checks),
        "wallet_clock_rejects": sum(row["wallet_clock_admissible"] is False for row in checks),
        "all_reference_checks_match": all(row[key] for row in checks for key in measured),
        "checks": sorted(checks, key=lambda row: row["panel_event"]),
        "scope": "Raw API, condition and exact-token history comparisons; these are not independent provenance chains.",
    }


def rpc_key(method, params):
    return hashlib.sha256(json.dumps([method, params], sort_keys=True).encode()).hexdigest()


class FrozenRPC:
    def __init__(self, rows):
        self.responses, self.used = {}, set()
        for row in rows:
            fields(row, ["method", "params", "result"], "RPC response", exact=True)
            if not isinstance(row["method"], str) or not isinstance(row["params"], list) or row["result"] is None:
                invalid("malformed cached RPC request/response")
            self.validate_join(row["method"], row["params"], row["result"])
            key = rpc_key(row["method"], row["params"])
            if key in self.responses:
                invalid("duplicate frozen RPC request")
            self.responses[key] = row["result"]
        if not self.responses:
            invalid("empty frozen RPC corpus")

    @staticmethod
    def validate_join(method, params, result):
        if method == "eth_getTransactionReceipt":
            fields(result, ["transactionHash", "logs", "blockNumber", "status"], "cached receipt")
            if len(params) != 1 or result["transactionHash"].lower() != params[0].lower():
                invalid("cached receipt does not join to requested transaction")
        elif method == "eth_getBlockByNumber":
            fields(result, ["number", "timestamp"], "cached block")
            if len(params) != 2 or (params[0].startswith("0x") and int(result["number"], 16) != int(params[0], 16)):
                invalid("cached block does not join to requested block number")
        elif method == "eth_getLogs":
            if len(params) != 1 or not isinstance(params[0], dict) or not isinstance(result, list):
                invalid("malformed cached log request/response")
            query = params[0]
            fields(query, ["address", "fromBlock", "toBlock", "topics"], "cached log request")
            for log in result:
                fields(log, ["address", "blockNumber", "topics", "data"], "cached log")
                if log["address"].lower() != query["address"].lower():
                    invalid("cached log does not join to requested contract")
                if not int(query["fromBlock"], 16) <= int(log["blockNumber"], 16) <= int(query["toBlock"], 16):
                    invalid("cached log lies outside the requested block interval")
                for index, value in enumerate(query["topics"]):
                    if value is not None and (
                            len(log["topics"]) <= index or log["topics"][index].lower() not in
                            [item.lower() for item in (value if isinstance(value, list) else [value])]):
                        invalid("cached log topic does not join to requested condition/signature")

    def __call__(self, method, params):
        key = rpc_key(method, params)
        if key not in self.responses:
            # Not FileNotFoundError/RuntimeError: the public candidate checker
            # must not turn a missing normalized input into an unclassified result.
            invalid(f"required frozen RPC response absent: {method} {key}")
        self.used.add(key)
        return self.responses[key]


@contextmanager
def replace_attribute(obj, name, value):
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)


def chain_checks(bundle, metrics):
    from analysis.studies.d1_rebuild import chain_reference_audit as chain
    from analysis.studies.d1_rebuild import candidate_clock_chain_audit as candidate
    trade_spec = document(bundle.role("audit_chain_sample"), ["head_block", "references"])
    condition_spec = document(bundle.role("audit_candidate_chain_sample"), ["head_block", "references"])
    for row in trade_spec["references"]:
        fields(row, ["transaction_hash", "wallet_sha256", "conditionId", "asset", "side",
                     "outcome_index", "trade_ts", "resolution_ts", "reference_payouts"],
               "trade-chain source specification", exact=True)
    for row in condition_spec["references"]:
        fields(row, ["sequence", "group", "conditionId", "resolution_ts", "reference_payouts"],
               "condition-chain source specification", exact=True)
    rpc = FrozenRPC(json_lines(bundle.role("audit_chain_rpc")))
    with replace_attribute(chain, "rpc", lambda cache, method, params: rpc(method, params)):
        topic = rpc("web3_sha3", ["0x" + chain.SIGNATURE.encode().hex()])
        v2 = rpc("web3_sha3", ["0x" + chain.V2_SIGNATURE.encode().hex()])
        checks = [
            chain.verify_reference(row, None, trade_spec["head_block"], topic, v2, number)
            for number, row in enumerate(trade_spec["references"], 1)
        ]
    result = chain.result_fields(checks)
    result.update({"schema_version": 1, "reference_head_block": trade_spec["head_block"],
                   "scope": "Declared sampled raw trade references decoded from cached public-chain receipts/logs/calls.",
                   "rpc_requests_used": len(rpc.used)})
    write_json(metrics / "chain_reference_20261024.json", result)

    references = condition_spec["references"]
    if (not references or len({row["conditionId"] for row in references}) != len(references)
            or len(references) > 30 or max(Counter(row["group"] for row in references).values()) > 10):
        invalid("invalid declared candidate-chain sample")
    generated = read_json(metrics / "candidate_clock_20261025/candidate_clock_reference_sample_20261025.json")["sample"]
    if canonical(references) != canonical(generated):
        invalid("declared candidate-chain sample differs from regenerated candidate sample")
    condition_rpc = FrozenRPC(json_lines(bundle.role("audit_candidate_chain_rpc")))
    checks = [candidate.check_reference(row, condition_rpc, condition_spec["head_block"]) for row in references]
    grouped = {name: dict(Counter(row["status"] for row in checks if row["group"] == name))
               for name in ("changed_decision", "ambiguous_reference", "agreement")}
    write_json(metrics / "candidate_clock_20261025/candidate_clock_chain_20261025.json", {
        "schema_version": 1, "run_status": "complete", "sample_size": len(checks),
        "reference_head_block": condition_spec["head_block"], "groups": grouped,
        "statuses": dict(Counter(row["status"] for row in checks)),
        "all_confirmed": all(row["status"] == "confirmed" for row in checks), "checks": checks,
        "rpc_requests_used": len(condition_rpc.used),
        "scope": "Declared condition sample, cached chain settlement time and payouts only.",
    })
    return {"trade_events": result["n_events"], "candidate_conditions": len(checks)}


def project_event_store(bundle, index_path):
    """Create only an owned in-memory projection; never open a source database."""
    spec = document(index_path, ["arm", "window", "wallets", "trades", "scores"])
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA temp_store=MEMORY")
    db.executescript("""
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE source_wallets(
            wallet_id INTEGER PRIMARY KEY,wallet TEXT UNIQUE,complete INTEGER,n_trades INTEGER,
            n_closed_positions INTEGER,positions_seen INTEGER,positions_usable INTEGER,
            positions_missing_condition INTEGER,positions_missing_clock INTEGER,positions_missing_outcome INTEGER);
        CREATE TABLE trade_events(
            event_id INTEGER PRIMARY KEY,wallet_id INTEGER,ts INTEGER,asset TEXT,condition_id TEXT,
            outcome_side TEXT,side TEXT,leader_price REAL,leader_size REAL,resolution_status INTEGER,
            resolution_ts INTEGER,outcome REAL,clock_source TEXT);
        CREATE TABLE resolution_events(
            resolution_id INTEGER PRIMARY KEY,wallet_id INTEGER,resolution_ts INTEGER,
            brier REAL,won REAL,return_per_dollar REAL);
        CREATE TABLE follow_trades(
            run_id TEXT,sequence INTEGER,leader_wallet TEXT,condition_id TEXT,price_source TEXT,
            follower_mid_price REAL,follower_fill_price REAL,cumvol_shares REAL,
            follower_return_pct REAL,follower_pnl REAL,row_json TEXT,PRIMARY KEY(run_id,sequence));
    """)
    fields(spec["window"], ["start_ts", "end_ts", "score_since_ts"], "candidate window", exact=True)
    for key, value in spec["window"].items():
        integer(value, key)
    db.executemany("INSERT INTO metadata VALUES (?,?)",
                   [(key, str(value)) for key, value in spec["window"].items()] +
                   [("source_summary", str(index_path))])
    units = set()
    for row in spec["wallets"]:
        if len(row) != len(WALLET_COLUMNS) or row[0] in units or row[2] not in (0, 1):
            invalid("invalid source-wallet metadata")
        units.add(row[0])
        for value in [row[0], *row[2:]]:
            integer(value, "source-wallet counter")
        db.execute("INSERT INTO source_wallets VALUES (?,?,?,?,?,?,?,?,?,?)", row)
    if not units:
        invalid("empty candidate cohort")

    def insert_tape(name, expected_length, query, transform):
        prior, pending, count = 0, [], 0
        for row in json_lines(bundle.declared(spec[name])):
            if not isinstance(row, list) or len(row) != expected_length or row[1] not in units:
                invalid(f"invalid candidate {name} row")
            integer(row[0], name + " identity", minimum=1)
            integer(row[2], name + " timestamp", minimum=1)
            if row[0] <= prior:
                invalid(f"candidate {name} must preserve increasing original identity order")
            prior = row[0]
            pending.append(transform(row))
            count += 1
            if len(pending) >= 10000:
                db.executemany(query, pending)
                pending.clear()
        db.executemany(query, pending)
        if count == 0:
            invalid(f"empty candidate {name} tape")
        return count

    def trade(row):
        for item in row[3:7]:
            if not isinstance(item, str) or not item:
                invalid("candidate trade missing token, condition, label or side")
        finite(row[7], "leader_price")
        finite(row[8], "leader_size")
        ref = row[9]
        if ref is None:
            status, stamp, payout, source = 0, None, None, None
        else:
            if not isinstance(ref, list) or len(ref) != 3:
                invalid("candidate reference must be null or [resolution_ts,payout,clock_source]")
            stamp, payout, source = ref
            if stamp is not None:
                integer(stamp, "candidate resolution_ts", minimum=1)
            if payout is not None and finite(payout, "candidate payout") not in (0, 1):
                invalid("candidate payout is not binary")
            status = 1 if stamp is None else 2 if payout is None else 3
        return [*row[:9], status, stamp, payout, source]

    def score(row):
        if finite(row[3], "score loss") < 0 or finite(row[4], "score won") not in (0, 1):
            invalid("invalid normalized score observation")
        finite(row[5], "score return")
        return row

    try:
        trades = insert_tape("trades", len(TRADE_COLUMNS),
                             "INSERT INTO trade_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", trade)
        scores = insert_tape("scores", len(SCORE_COLUMNS),
                             "INSERT INTO resolution_events VALUES (?,?,?,?,?,?)", score)
        db.executescript("""
            CREATE INDEX trade_time ON trade_events(ts,event_id);
            CREATE INDEX resolution_time ON resolution_events(resolution_ts,resolution_id);
        """)
        db.commit()
        return db, {"trade_rows": trades, "score_rows": scores}
    except BaseException:
        db.close()
        raise


class CompleteAcceptedPriceStore:
    """Total lookup over a declared complete accepted-event store.

    Absence is an intentional conditional-design result, not a quote-data
    failure. The underlying full accepted event set is recomputed by `primary`.
    No other adapter in this module gives missing facts this meaning.
    """
    def __init__(self, rows):
        from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key
        self.key = event_key
        self.rows = {}
        for row in rows:
            key = self.key(row)
            if key in self.rows:
                invalid("duplicate identity in complete accepted-event price store")
            fields(row, ["follower_mid_price", "oracle_price_ts", "price_source"], "accepted price")
            self.rows[key] = {"p": finite(row["follower_mid_price"], "accepted price"),
                              "t": integer(row["oracle_price_ts"], "accepted observation"),
                              "source": row["price_source"]}
        if not self.rows:
            invalid("empty complete accepted-event price store")

    def __call__(self, event, entry):
        if entry != event["trade_ts"] + 3600:
            invalid("accepted-event price store only supports the original one-hour target")
        key = self.key(event)
        return self.rows[key] if key in self.rows else None


def candidate_replays(bundle, metrics, out):
    from analysis.studies.d1_rebuild import oos_sqlite_study as sql
    from analysis.studies.d1_rebuild import follow_cap_binding_audit as cap
    replay, caps = {}, {}
    for arm, folder in FOLDERS.items():
        source = metrics / folder / "complete_wallets_ledger.json.gz"
        frozen = cap.load_trades(source)
        index_path = bundle.role("audit_candidate_" + arm)
        db, counts = project_event_store(bundle, index_path)
        sentinel = out / "analysis/source_audits" / (arm + "-memory-only")

        def open_owned(path):
            if path != sentinel:
                invalid("attempt to open anything except the owned memory projection")
            return db

        directory = out / "analysis/source_audits" / arm
        try:
            with replace_attribute(sql, "open_event_db", open_owned):
                summary = sql.run_disk_simulator(
                    sentinel, directory, price_oracle=CompleteAcceptedPriceStore(frozen), prefetch=False)
        finally:
            db.close()
        comparison = cap.compare_ledgers(frozen, cap.load_trades(Path(summary["ledger"])))
        if not comparison["equivalent"]:
            invalid(f"{arm}: source-audit candidate replay does not recover the complete accepted event set")
        replay[arm] = {
            "source_ledger_sha256": sha256(source), "ledger_comparison": comparison,
            "candidate_accounting": summary["candidate_accounting"],
            "diagnostics": summary["input_diagnostics"], "price_client_stats": None,
            "scope": (
                "Selection replay conditional on the complete frozen accepted-event price store. "
                "price_missing means absent from that store, not absent historical quotes."
            ),
            "normalized_tape_counts": counts,
        }
        caps[arm] = {
            "frozen_events": len(frozen), "reproduced_events": summary["candidate_accounting"]["accepted_events"],
            "selected_ledger_comparison": comparison, "selected_ledger_equivalent": comparison["equivalent"],
            "follow_cap_diagnostics": {key: value for key, value in summary["input_diagnostics"].items()
                                       if "follow_cap" in key},
            "cells": summary["cells"], "scope": replay[arm]["scope"],
        }
    write_json(metrics / "follow_cap_binding_audit_20260726.json", {
        "schema_version": 1, "arms": caps,
        "all_selected_ledgers_equivalent": all(row["selected_ledger_equivalent"] for row in caps.values()),
    })
    return replay


def delay_checks(bundle, metrics):
    from analysis.studies.d1_rebuild import wi212_latency_decay_audit as delay
    facts = document(bundle.role("audit_delay_observations"), ["parameters", "arms"])
    if facts["parameters"] != PARAMETERS:
        invalid("delay/reference parameter declaration differs from the frozen source-audit design")
    rejected = document(bundle.role("audit_delay_one_minute_lookups"), ["delay_seconds", "arms"])
    if rejected["delay_seconds"] != 60:
        invalid("rejected lookup supplement is not the one-minute target")
    params, residual, floor_arms = facts["parameters"], [], {}
    result = {"design": {"delays_seconds": params["delays_seconds"],
                         "headline_delay_seconds": params["headline_delay_seconds"], "premium": params["premium"]}}
    for arm, folder in FOLDERS.items():
        controlling = delay.load_controlling_events(metrics / folder / "complete_wallets_ledger.json.gz")
        arm_facts = facts["arms"][arm]
        fields(arm_facts, ["events", "observations"], "delay arm", exact=True)
        order, events, last_id = [], {}, 0
        for row in arm_facts["events"]:
            fields(row, ["source_event_id", "trade_ts", "leader_wallet", "conditionId",
                         "outcome_side", "resolution_ts", "outcome"], "delay event", exact=True)
            identity = integer(row["source_event_id"], "original delay event id", minimum=1)
            if identity <= last_id:
                invalid("delay events must preserve strictly increasing original event_id order")
            last_id = identity
            key = delay.event_key(row)
            if key in events or key not in controlling:
                invalid("duplicate/out-of-frame delay event")
            if any(row[keyname] != controlling[key][keyname] for keyname in ("outcome", "resolution_ts")):
                invalid("delay event primitives disagree with controlling event outcome/clock")
            events[key] = {**row, "wallet": row["leader_wallet"]}
            order.append(key)
        if set(events) != set(controlling):
            invalid("delay event set does not equal the direct-history controlling set")
        quoted = {seconds: {} for seconds in params["delays_seconds"]}
        for row in arm_facts["observations"]:
            fields(row, ["event", "delay_seconds", "t", "p"], "accepted delay quote", exact=True)
            key, seconds = tuple(row["event"]), row["delay_seconds"]
            if key not in events or seconds not in quoted or key in quoted[seconds]:
                invalid("duplicate/unknown event-delay observation")
            integer(row["t"], "delay quote time")
            finite(row["p"], "delay quote price")
            quoted[seconds][key] = {"t": row["t"], "p": row["p"], "source": delay.PRICE_SOURCE}
        priced, coverage = {}, {}
        # Public repricer validates the primitives; absence here explicitly
        # means an unexposed rejected lookup, never a measured empty response.
        for seconds in params["delays_seconds"]:
            for key, quote in quoted[seconds].items():
                event = events[key]
                entry = event["trade_ts"] + seconds
                if not entry <= quote["t"] < event["resolution_ts"] or not 0 <= quote["p"] <= .99:
                    invalid("declared accepted delay observation fails primitive admissibility")
            subset = {key: events[key] for key in order if key in quoted[seconds]}
            priced[seconds], _ = delay.reprice_delay(
                subset, seconds, lambda event, entry: quoted[seconds][delay.event_key(event)])
            if set(priced[seconds]) != set(quoted[seconds]):
                invalid("public repricer rejected a declared accepted delay observation")
            coverage[seconds] = {
                "requested": len(events), "accepted": len(priced[seconds]),
                "coverage_share": round(len(priced[seconds]) / len(events), 8),
            }
        if set(priced[3600]) != set(controlling):
            invalid("one-hour delay observations fail complete controlling-event recovery")
        common = set.intersection(*(set(value) for value in priced.values()))
        # Supplement every omitted pre-resolution one-minute lookup, or
        # explicitly mark it unrecovered. Never substitute an empty response.
        extra, unknown = {}, []
        for row in rejected["arms"][arm]:
            fields(row, ["event", "status", "quote", "source_response_sha256"], "one-minute lookup", exact=True)
            key = tuple(row["event"])
            if key not in events or key in quoted[60] or key in extra:
                invalid("invalid rejected-lookup identity")
            if row["status"] not in ("observed", "empty", "unrecovered"):
                invalid("unknown rejected-lookup status")
            if row["status"] == "observed":
                fields(row["quote"], ["p", "t", "source"], "rejected quote", exact=True)
                finite(row["quote"]["p"], "rejected quote price")
                integer(row["quote"]["t"], "rejected quote timestamp")
            elif row["quote"] is not None:
                invalid("empty/unrecovered lookup carries an observation")
            extra[key] = row
            if row["status"] == "unrecovered":
                unknown.append(key)
        wanted = {key for key, event in events.items()
                  if event["trade_ts"] + 60 < event["resolution_ts"] and key not in quoted[60]}
        if set(extra) != wanted:
            invalid("one-minute lookup supplement omits or adds an undeclared lookup")
        if unknown:
            residual.append({"arm": arm, "field": "/delays/0/coverage/excluded/infeasible_fill",
                             "unrecovered_lookups": len(unknown),
                             "reason": "No claim about one-minute rejection causes is supported."})
        else:
            def oracle(event, entry):
                key = delay.event_key(event)
                if key in quoted[60]:
                    return quoted[60][key]
                row = extra[key]
                return row["quote"] if row["status"] == "observed" else None
            full, detail = delay.reprice_delay(events, 60, oracle)
            if set(full) != set(priced[60]):
                invalid("recovered one-minute rejected lookups change the frozen accepted event set")
            coverage[60] = detail
        rows = []
        for index, seconds in enumerate(params["delays_seconds"]):
            seed, draws = params["delay_bootstrap_seed"], params["delay_bootstrap_draws"]
            rows.append({
                "delay_seconds": seconds, "coverage": coverage[seconds],
                "available_event_summary": delay.inference_summary(priced[seconds].items(), events, draws, seed + index),
                "common_support_summary": delay.inference_summary(
                    ((key, priced[seconds][key]) for key in sorted(common)), events, draws, seed + 100 + index),
                "paired_vs_one_hour": delay.paired_difference_summary(common, priced, seconds, events, draws, seed + 200 + index),
            })
        result[arm] = {
            "common_support": {"n": len(common), "share_of_controlling_events": round(len(common) / len(events), 8)},
            "delays": rows,
            "scope": "Fixed controlling events; original event_id insertion order is retained for seeded cluster resampling.",
        }
        if all("leader_price" in row for row in controlling.values()):
            priced_floor = {}
            for seconds in params["delays_seconds"]:
                priced_floor[seconds] = {}
                for key, item in priced[seconds].items():
                    fill = max(float(item["mid_price"]) + params["premium"], float(controlling[key]["leader_price"]))
                    priced_floor[seconds][key] = {
                        **item,
                        "fill_price": fill,
                        "return_pct": delay._return_pct(float(events[key]["outcome"]), fill),
                    }
            floor_rows = []
            for index, seconds in enumerate(params["delays_seconds"]):
                seed, draws = params["delay_bootstrap_seed"], params["delay_bootstrap_draws"]
                floor_rows.append({
                    "delay_seconds": seconds, "coverage": coverage[seconds],
                    "available_event_summary": delay.inference_summary(
                        priced_floor[seconds].items(), events, draws, seed + index),
                    "common_support_summary": delay.inference_summary(
                        ((key, priced_floor[seconds][key]) for key in sorted(common)),
                        events, draws, seed + 100 + index),
                    "paired_vs_one_hour": delay.paired_difference_summary(
                        common, priced_floor, seconds, events, draws, seed + 200 + index),
                })
            floor_arms[arm] = {
                "common_support": {"n": len(common), "share_of_controlling_events": round(len(common) / len(events), 8)},
                "delays": floor_rows,
                "scope": "Fixed controlling events repriced under fill = max(m + c, p_leader).",
            }
    result["coverage"] = {
        "computed": ["accepted quote repricing", "common support", "lag", "paired inference", "one-minute lookups when complete"],
        "not_reproduced": ["event-store recovery census", "other-delay rejection causes", "original runtime/cache counters"],
        "residual_claim_fields": residual,
    }
    write_json(metrics / "wi212_latency_decay_audit_60d.json", result)
    if len(floor_arms) == len(FOLDERS):
        write_json(metrics / "leader_price_floor_delay_60d_20261119.json", {
            "schema_version": 1,
            "rule": "leader_fill_floor: fill = max(m + c, p_leader)",
            "design": result["design"],
            **floor_arms,
        })
    return result["coverage"]


def source_audits(bundle, metrics, out):
    from analysis.studies.d1_rebuild import protocol_validation_audit as protocol
    started = time.monotonic()
    conditions, clocks = condition_accounting(json_lines(bundle.role("audit_conditions")))
    write_json(metrics / "condition_legacy_exclusion_audit.json", conditions)
    write_json(metrics / "condition_resolution_map_v2_summary.json", clocks)
    panel = reference_panel(document(bundle.role("audit_reference_panel"), ["seed", "rows"]))
    full_panel = reference_panel(document(bundle.role("audit_reference_full_panel"), ["seed", "rows"]))
    benchmark = protocol.benchmark()
    chain = chain_checks(bundle, metrics)
    replay = candidate_replays(bundle, metrics, out)
    result = {
        "schema_version": 1, "benchmark": benchmark, "reference_panel": panel,
        "candidate_replay": replay, "dependence": protocol.dependence_checks(out),
        "passed": benchmark["contract_correct"] == benchmark["n_cases"] and panel["all_reference_checks_match"],
    }
    write_json(metrics / "protocol_validation_20261024.json", result)
    write_json(metrics / "protocol_full_panel_20261024.json", {
        "schema_version": 1, "benchmark": benchmark, "reference_panel": full_panel,
        "dependence": result["dependence"],
        "passed": benchmark["contract_correct"] == benchmark["n_cases"] and full_panel["all_reference_checks_match"],
    })
    latency = delay_checks(bundle, metrics)
    return {
        "dependencies": COMPONENTS["source_audits"]["dependencies"],
        "required_roles": ROLE_SCHEMAS, "outputs": REFERENCE_FILES,
        "condition_records": conditions["records"], "reference_panel_events": panel["sample_size"],
        "full_reference_panel_events": full_panel["sample_size"],
        "chain": chain, "delay_coverage": latency,
        "elapsed_seconds": round(time.monotonic() - started, 6),
        "producer_sha256": sha256(Path(__file__)),
    }


RUNNERS = {"source_audits": source_audits}


class FragmentBundle:
    """Standalone parity harness; parent composes the final shared manifest."""
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.manifest = read_json(self.root / "audit_manifest_fragment.json")
        self.files = {row["path"]: row for row in self.manifest["files"]}
        self.roles = {row["role"]: row["path"] for row in self.files.values() if "role" in row}
        if len(self.files) != len(self.manifest["files"]):
            invalid("duplicate audit fragment path")
        for name in self.files:
            self.declared(name)

    def declared(self, name):
        from pathlib import PurePosixPath
        rel = PurePosixPath(name)
        if name not in self.files or rel.is_absolute() or ".." in rel.parts or "\\" in name or ":" in name:
            invalid("undeclared or escaping audit input path")
        path = self.root / name
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            invalid("audit input symlink/escape")
        row = self.files[name]
        if not path.is_file() or path.stat().st_size != row["bytes"] or sha256(path) != row["sha256"]:
            invalid(f"frozen audit input missing/changed: {name}")
        return path

    def role(self, name):
        if name not in self.roles:
            invalid(f"required source-audit role missing: {name}")
        return self.declared(self.roles[name])


def install_read_guard(author_root, allowed_roots):
    """CLI-only audit hook; never changes the import state of the main runner."""
    import sys
    denied = author_root.resolve()
    allowed = [Path(root).resolve() for root in [sys.prefix, *allowed_roots]]
    blocked = []

    def guard(event, args):
        if event not in ("open", "sqlite3.connect") or not args:
            return
        value = args[0]
        if not isinstance(value, (str, bytes, os.PathLike)) or value == ":memory:":
            return
        path = Path(os.fsdecode(value)).resolve()
        if path.is_relative_to(denied) and not any(path.is_relative_to(root) for root in allowed):
            blocked.append(str(path))
            raise PermissionError(f"source-audit reader forbids author files: {path}")

    sys.addaudithook(guard)
    probe = denied / "analysis/data/condition_resolution_map_v2.sqlite"
    try:
        with probe.open("rb"):
            invalid("source-audit read guard allowed a protected original")
    except PermissionError:
        pass
    else:
        invalid("source-audit read guard probe failed")
    return blocked


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", type=Path, required=True)
    parser.add_argument("--replayed-root", type=Path, required=True)
    parser.add_argument("--reference-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--guard-author-root", type=Path,
                        help="Deny author-project reads except the explicit normalized facts, public code and regenerated dependencies.")
    args = parser.parse_args(argv)
    if args.out.exists():
        parser.error("--out must be new")
    args.out.mkdir(parents=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(args.out / "audit.log", encoding="utf-8")])
    logging.Formatter.converter = time.gmtime
    metrics = args.out / "analysis/metrics_v2"
    blocked = None
    if args.guard_author_root:
        blocked = install_read_guard(args.guard_author_root, [
            args.facts, args.replayed_root, args.reference_root, args.out, Path(__file__).parent])
    # Only regenerated dependency artifacts, not recorded final summaries.
    for name in [folder + "/complete_wallets_ledger.json.gz" for folder in FOLDERS.values()] + [
            "candidate_clock_20261025/candidate_clock_reference_sample_20261025.json"]:
        source, target = args.replayed_root / "analysis/metrics_v2" / name, metrics / name
        if not source.is_file():
            invalid(f"regenerated primary/candidate dependency missing: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(source, target)
    bundle = FragmentBundle(args.facts)
    with offline():
        details = source_audits(bundle, metrics, args.out)
    # Reference comparisons happen only after every calculation is complete.
    from verify_copy_trading_reproduction import compare
    comparisons = {}
    for name in REFERENCE_FILES:
        reference = args.reference_root / "analysis/metrics_v2" / name
        actual = metrics / name
        comparison = compare(read_json(reference), read_json(actual))
        comparisons[name] = {
            "reference_sha256": sha256(reference), "output_sha256": sha256(actual), **comparison}
    write_json(args.out / "audit_parity.json", {
        "details": details, "files": comparisons,
        "input_manifest_sha256": sha256(args.facts / "audit_manifest_fragment.json"),
        "code_sha256": {name: sha256(Path(__file__).with_name(name)) for name in (
            "copy_trading_repro_audits.py", "prepare_copy_trading_audits.py", "test_copy_trading_repro_audits.py")},
        "command": __import__("sys").argv,
        "read_guard": {"enabled": blocked is not None, "blocked_paths": blocked,
                       "scope": "Protected original source-store read is actively tested; no network is permitted during calculations."},
    })
    mismatches = [{"file": name, **row} for name, result in comparisons.items()
                  for row in result["checks"] if not row["passed"]]
    LOG.info("Compared numeric fields=%d mismatches=%d; missing fields remain explicitly enumerated in audit_parity.json",
             sum(len(row["checks"]) for row in comparisons.values()), len(mismatches))
    if mismatches:
        LOG.error("Parity differences: %s", canonical(mismatches))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
