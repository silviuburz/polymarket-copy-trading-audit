"""Replay the public fixed-grid engine without the author's stores or services."""
from __future__ import annotations

from collections import OrderedDict, Counter
from dataclasses import asdict
import gzip
import json
import logging
import math
from pathlib import Path
import sqlite3

import numpy as np

from reproduce_copy_trading import (
    InputContractError, canonical, invalid, json_lines, read_json, sha256, write_json,
)
from analysis.studies.d1_rebuild import methods_expansion_runner as runner
from analysis.studies.d1_rebuild import methods_expansion_simulator as engine
from analysis.studies.d1_rebuild.methods_expansion_common import canonical_hash

LOG = logging.getLogger("copy_trading_reproduction")


def case_key(selection, execution, start, end, carry, arm):
    return canonical({
        "selection": asdict(selection) if not isinstance(selection, dict) else selection,
        "execution": asdict(execution) if not isinstance(execution, dict) else execution,
        "start": start, "end": end, "carry_from": carry, "arm": arm,
    })


def compact_completed_arm(roots, directory, out):
    """Keep numeric case summaries after every consumer has used the arm's traces."""
    traces = {}

    def rewrite(value):
        if isinstance(value, list):
            return [rewrite(child) for child in value]
        if not isinstance(value, dict):
            return value
        result = {key: rewrite(child) for key, child in value.items()}
        if "evidence_file" not in result:
            return result
        name = result.pop("evidence_file")
        expected = result.pop("evidence_sha256")
        path = (directory / name).resolve()
        if (path.parent != directory.resolve() or path.is_symlink()
                or not name.endswith(".json.gz")):
            invalid("case trace is outside the completed output arm")
        if name not in traces:
            if not path.is_file() or sha256(path) != expected:
                invalid("case trace changed before summary retention")
            summary = directory / (name[:-8] + ".summary.json")
            if not summary.is_file():
                invalid("case trace has no retained numeric summary")
            traces[name] = {
                "summary": summary.relative_to(out).as_posix(),
                "computed_trace_sha256": expected,
            }
        elif traces[name]["computed_trace_sha256"] != expected:
            invalid("conflicting case trace fingerprints")
        result["case_summary"] = traces[name]["summary"]
        result["candidate_trace"] = {
            "sha256": expected, "retained": False,
            "scope": "Computed transiently; all numeric summaries are retained and trace bytes are regenerable from the declared inputs.",
        }
        return result

    for path in sorted(directory.glob("*.summary.json")):
        write_json(path, rewrite(read_json(path)))
    for root in roots:
        revised = rewrite(root)
        root.clear()
        root.update(revised)
    write_json(directory / "CASE_SUMMARY_INDEX.json", {
        "schema_version": 1,
        "scope": "The minimum workflow retains numeric case outputs and computed trace fingerprints, not duplicate per-candidate trace payloads.",
        "summaries": [
            {**record, "summary_sha256": sha256(out / record["summary"])}
            for record in traces.values()
        ],
    })
    for name in traces:
        (directory / name).unlink()


class FactsContext(engine.Context):
    """Public selection/candidate methods over an owned normalized projection."""

    def __init__(self, bundle, arm, directory):
        index_path = bundle.role("expansion_" + arm)
        document = read_json(index_path)
        if document.get("schema_version") != 1 or document.get("arm") != arm:
            invalid("unsupported expansion index or arm")
        self.arm, self.directory = arm, directory
        directory.mkdir(parents=True)
        self.start, self.end, self.score_start = (
            document["start"], document["end"], document["score_start"])
        self.wallets = {int(unit): wallet for unit, wallet in document["wallets"]}
        if (len(self.wallets) != len(document["wallets"])
                or len(set(self.wallets.values())) != len(self.wallets)
                or any(not isinstance(wallet, str) or not wallet or wallet != wallet.lower()
                       for wallet in self.wallets.values())):
            invalid("duplicate normalized wallet unit")
        self.source_digest = sha256(index_path)
        self.economic_digest = sha256(bundle.declared(document["scores"]))
        self.clock_overlay_digest = document["normalization"]["strict_clock_overlay_sha256"]
        self.entity_digest = document["normalization"]["entity_exclusions_sha256"]
        self.excluded_units = set()
        self.days = engine.days_between(self.start, self.end)
        calendar = dict(json_lines(bundle.declared(document["calendar"])))
        self.times = np.array([calendar.get(day, day * engine.DAY) for day in self.days], dtype=np.int64)
        self.supported_slots = {tuple(row) for row in json_lines(bundle.declared(document["supported_slots"]))}
        self.cached_selections, self.feature_cache = OrderedDict(), OrderedDict()
        self.path = directory / "simulation_context.sqlite"
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.executescript("""
            CREATE TABLE trades(
                event_id INTEGER PRIMARY KEY,unit INTEGER,ts INTEGER,day INTEGER,asset TEXT,
                condition_id TEXT,label TEXT,side TEXT,leader_price REAL,size REAL,
                resolution_status INTEGER,resolution_ts INTEGER,payout REAL,clock_source TEXT);
            CREATE TABLE slots(
                plan_id TEXT,day INTEGER,unit INTEGER,rank_ts INTEGER,score_count INTEGER,
                buy_count INTEGER,spell INTEGER,spell_start INTEGER,trailing_buys INTEGER,
                PRIMARY KEY(plan_id,day,unit));
        """)
        pending = []
        for row in json_lines(bundle.declared(document["trades"])):
            if len(row) != 14 or row[1] not in self.wallets or row[3] != row[2] // engine.DAY:
                invalid("invalid normalized expansion trade")
            if row[7] == "BUY" and (row[3], row[1]) not in self.supported_slots:
                invalid("BUY tape extends beyond its declared unit-day support")
            pending.append(row)
            if len(pending) >= 10000:
                self.db.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", pending)
                pending.clear()
        self.db.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", pending)
        self.db.executescript("""
            CREATE INDEX trades_unit_day ON trades(unit,day,ts,event_id);
            CREATE INDEX slots_plan ON slots(plan_id,day,unit);
        """)
        if arm == "historical":
            self.db.execute("""CREATE INDEX trades_sell_token
                ON trades(unit,asset,side,ts,event_id) WHERE side='SELL'""")
        self.db.commit()
        self.score_columns = {}
        previous, rows = None, []

        def finish():
            if previous is not None:
                self.score_columns[previous] = np.asarray(rows, dtype=float).reshape((-1, 6))

        prior_key = None
        for row in json_lines(bundle.declared(document["scores"])):
            if len(row) != 8 or row[1] not in self.wallets:
                invalid("invalid normalized expansion score fact")
            identity, unit, stamp, loss, won, legacy, pnl, cost = row
            if (type(identity) is not int or type(unit) is not int or type(stamp) is not int
                    or not isinstance(loss, (int, float)) or not math.isfinite(loss) or loss < 0
                    or won not in (0., 1.)
                    or not isinstance(legacy, (int, float)) or not math.isfinite(legacy)
                    or any(value is not None and (
                        isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value)) for value in (pnl, cost))):
                invalid("nonfinite or incompatible normalized score primitive")
            order = unit, stamp, identity
            if prior_key is not None and order <= prior_key:
                invalid("score facts must be ordered by unit, timestamp, resolution_id")
            prior_key = order
            if unit != previous:
                finish()
                previous, rows = unit, []
            rows.append([stamp, loss, won, legacy,
                         np.nan if pnl is None else pnl, np.nan if cost is None else cost])
        finish()
        self.buy_times = {}
        for unit, stamps in json_lines(bundle.declared(document["buys"])):
            if (unit not in self.wallets or unit in self.buy_times or stamps != sorted(stamps)
                    or any(type(stamp) is not int for stamp in stamps)):
                invalid("invalid normalized buy-time series")
            self.buy_times[unit] = np.asarray(stamps, dtype=np.int64)
        if set(self.buy_times) != set(self.wallets):
            invalid("buy-time series must include every normalized wallet, including empty series")
        for unit in self.wallets:
            self.score_columns.setdefault(unit, np.empty((0, 6), dtype=float))

    def select(self, config):
        identity, summary = super().select(config)
        if any((row["day"], row["unit"]) not in self.supported_slots for row in summary["slots"]):
            invalid("recomputed selection leaves the frozen candidate-tape support; incompatible input bundle")
        return identity, summary

    def candidates(self, identity, start, end):
        for row in super().candidates(identity, start, end):
            self.current_event_id = row["event_id"]
            yield row


class FrozenQuotes:
    """A missing input is fatal; only separately recorded failures are replayed."""

    def __init__(self, bundle, index_path, out, failures):
        index = read_json(index_path)
        # Lookup rows are already frozen in the bundle. This disposable index
        # stays in memory to preserve the required free-disk reserve.
        self.path = None
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""CREATE TABLE quotes(
            asset TEXT,condition_id TEXT,target INTEGER,secondary INTEGER,status TEXT,observation TEXT,
            PRIMARY KEY(asset,condition_id,target,secondary)) WITHOUT ROWID""")
        pending = []
        for row in json_lines(bundle.declared(index["quotes"])):
            if len(row) != 6 or row[4] not in ("available", "empty"):
                invalid("unsupported normalized quote status")
            if row[4] == "available":
                observation = row[5]
                if (not isinstance(observation, dict) or type(observation.get("t")) is not int
                        or observation.get("source") is None):
                    invalid("available quote lacks timestamp/source")
            elif row[5] is not None:
                invalid("empty quote must not contain an observation")
            pending.append((*row[:5], canonical(row[5])))
            if len(pending) >= 10000:
                self.db.executemany("INSERT INTO quotes VALUES (?,?,?,?,?,?)", pending)
                pending.clear()
        self.db.executemany("INSERT INTO quotes VALUES (?,?,?,?,?,?)", pending)
        self.db.commit()
        self.failures, self.active_case, self.current_context = failures, None, None
        self.producer_sha256 = sha256(Path(__file__))
        self.dependency_fingerprint = sha256(index_path)
        self.prefetched_cases = set()

    def prefetch_candidates(self, candidates, delay):
        # All lookup facts are already local. Do not query or populate any API cache.
        return None

    def get_price_at(self, asset, target, *, condition_id, allow_secondary=False):
        event_id = getattr(self.current_context, "current_event_id", None)
        key = (self.active_case, str(asset), condition_id, int(target), event_id)
        if key in self.failures:
            raise OSError("frozen recorded request failure; unknown cap states must propagate")
        row = self.db.execute(
            "SELECT status,observation FROM quotes WHERE asset=? AND condition_id=? AND target=? AND secondary=?",
            (str(asset), condition_id, int(target), int(allow_secondary)),
        ).fetchone()
        if row is None:
            raise InputContractError(
                "required frozen quote lookup absent (not a known empty response or recorded failure): "
                f"asset={asset} condition={condition_id} target={target} secondary={allow_secondary}")
        return json.loads(row[1]) if row[0] == "available" else None

    def close(self):
        self.db.close()


def write_cumulative_checkpoints(arms, metrics):
    cumulative = {
        arm: result.pop("cumulative_checkpoints")
        for arm, result in arms.items()
    }
    write_json(metrics / "methods_expansion_20261114/d1_cumulative_checkpoints.json", {
        "schema_version": 1,
        "status": "complete",
        "scope": "Supplementary retrospective 30-day cumulative cutoffs of the unchanged baseline policy. Signal time defines inclusion; accepted follows are held to settlement using captured outcomes. Not as-of-cutoff liquidation, independent replications, or pre-specified tests.",
        "cap_mode": "carried_from_arm_start",
        "arms": {arm: windows for arm, windows in cumulative.items() if windows},
        "producer_sha256": sha256(Path(__file__)),
        "view_producer_sha256": runner.RUNNER_SHA256,
    })


def run(bundle, metrics, out):
    workspace = out / "analysis/expansion_replay"
    workspace.mkdir(parents=True)
    failures = set()
    for row in json_lines(bundle.role("frozen_quote_failures")):
        failures.add((canonical(row["case"]), str(row["asset"]), row["conditionId"],
                      row["target"], row["event_id"]))
    original_run_case, original_early_exit = runner.run_case, runner.early_exit

    def run_case(context, selection, execution, client, directory, quotes,
                 start=None, end=None, carry=None):
        first = context.start if start is None else start
        last = context.end if end is None else end
        client.current_context = context
        client.active_case = case_key(selection, execution, first, last, carry, context.arm)
        return original_run_case(context, selection, execution, client, directory, quotes,
                                 start, end, carry)

    def early_exit(context, baseline, directory, client):
        client.current_context = None
        client.active_case = canonical({"kind": "historical_sell"})
        return original_early_exit(context, baseline, directory, client)

    from analysis.studies.d1_rebuild import leader_price_floor_audit as floor_audit
    # Adapters only: all selection, cap, gate, uncertainty and estimator code is public.
    runner.run_case, runner.early_exit = run_case, early_exit
    arms = {label: {} for label in runner.FILENAMES}
    spec = {"periods": {"historical_blocks": bundle.contract["parameters"]["expansion"]["historical_blocks"]}}
    floor_results, floor_orders = [], []
    floor_entries_count, floor_orders_count = 0, 0
    floor_diagnostics_150 = None
    premium = bundle.contract["parameters"]["premium"]
    try:
        for arm in ("historical", "prospective60", "prospective150"):
            directory = workspace / arm
            context = FactsContext(bundle, arm, directory / "context")
            client = FrozenQuotes(bundle, bundle.role("expansion_" + arm), directory, failures)
            evidence = directory / "evidence"
            evidence.mkdir()
            frozen, frozen_rows = runner.frozen_quotes(out, arm)
            try:
                for deliverable, method in (("D1", runner.d1), ("D2", runner.d2), ("D3", runner.d3), ("D4", runner.d4)):
                    targets = [(arm, context.end)]
                    if arm == "prospective150":
                        targets.append(("prospective120", runner.END120))
                    for target, end in targets:
                        context.arm, context.end = target, end
                        args = (context, client, evidence, frozen, frozen_rows, spec) if deliverable == "D1" else (
                            context, client, evidence, frozen)
                        arms[deliverable][target] = method(*args)
                        LOG.info("Expansion deliverable=%s arm=%s complete", deliverable, target)
                    context.arm, context.end = arm, read_json(bundle.role("expansion_" + arm))["end"]
                targets = (arm, "prospective120") if arm == "prospective150" else (arm,)
                arm_docs = {
                    filename.removesuffix(".json"): {
                        "arms": {
                            target: ({k: v for k, v in arms[deliverable][target].items()
                                      if k != "cumulative_checkpoints"}
                                     if deliverable == "D1" else arms[deliverable][target])
                            for target in targets
                        }
                    }
                    for deliverable, filename in runner.FILENAMES.items()
                }
                cp_arms = {
                    target: arms["D1"][target]["cumulative_checkpoints"]
                    for target in targets if arms["D1"][target].get("cumulative_checkpoints")
                }
                res_part, ord_part, diag_part, ent_n, ord_n = floor_audit.audit_arm_documents(
                    arm_docs, {"arms": cp_arms} if cp_arms else None, evidence, premium=premium)
                floor_results.extend(res_part)
                floor_orders.extend(ord_part)
                floor_entries_count += ent_n
                floor_orders_count += ord_n
                if diag_part is not None:
                    floor_diagnostics_150 = diag_part
                compact_completed_arm(
                    [arms[deliverable][target]
                     for deliverable in runner.FILENAMES for target in targets],
                    evidence, out,
                )
            finally:
                client.close()
                context.db.close()
                # Only owned projections are removed; inputs are never writable.
                for projection in (client.path, context.path):
                    if projection is None:
                        continue
                    if not projection.resolve().is_relative_to(workspace.resolve()):
                        invalid("refusing to remove a projection outside the new output workspace")
                    projection.unlink()
    finally:
        runner.run_case, runner.early_exit = original_run_case, original_early_exit
    write_cumulative_checkpoints(arms["D1"], metrics)
    for deliverable, filename in runner.FILENAMES.items():
        write_json(metrics / "methods_expansion_20261112" / filename, {
            "schema_version": 1, "status": "complete", "deliverable": deliverable,
            "arms": arms[deliverable], "missing_arms": [],
            "scope": bundle.contract["components"]["expansion"]["scope"],
            "producer_sha256": sha256(Path(__file__)),
            "case_summary_directory_by_storage_arm": {
                arm: f"analysis/expansion_replay/{arm}/evidence"
                for arm in ("historical", "prospective60", "prospective150")
            },
        })
    cases = {}

    def collect(value):
        if isinstance(value, dict):
            if all(field in value for field in ("case_id", "first_exit", "candidate_trace")):
                cases[value["case_id"]] = value
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(arms)
    incomplete = sorted(key for key, value in cases.items() if not value["policy_coverage_complete"])
    write_json(metrics / "methods_expansion_20261112/QUOTE_COVERAGE_DIAGNOSTICS.json", {
        "unique_policy_cases": len(cases), "incomplete_policy_case_count": len(incomplete),
        "incomplete_policy_case_ids": incomplete,
        "interpretation": "Only recorded failures propagate uncertainty; missing input facts abort reproduction.",
    })
    floor_inputs = [
        floor_audit.file_entry(f"summary_{filename.split('_')[0]}",
                               metrics / "methods_expansion_20261112" / filename)
        for filename in runner.FILENAMES.values()
    ] + [
        floor_audit.file_entry("cumulative_checkpoints",
                               metrics / "methods_expansion_20261114/d1_cumulative_checkpoints.json"),
    ]
    write_json(
        metrics / "leader_price_floor_cases_20261119.json",
        floor_audit.build_cases_floor_report(
            floor_results, floor_orders, entries_count=floor_entries_count,
            orders_count=floor_orders_count, prospective_150_diagnostics=floor_diagnostics_150,
            inputs=floor_inputs, premium=premium,
        ),
    )
    return {"unique_policy_cases": len(cases), "incomplete_policy_cases": len(incomplete)}
