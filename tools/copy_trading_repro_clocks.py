"""Portable clock replays from normalized observations, not recorded summaries.

A1 uses the public candidate-clock instrument and the quote-update schedule in
recovered October event 2246. A2 ports the ranking and policy loops in recovered
events 2259 and 2269. Those archived scripts are provenance, not runtime imports.
All series retain source row order, including equal-time score observations.
"""
from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import Counter
import copy
import gzip
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from reproduce_copy_trading import (
    invalid, json_lines, read_json, sha256, write_json,
)

DAY = 86400
PARAMETERS = {
    "lookback_days": 90, "minimum_resolutions": 10, "top_k": 10,
    "delay_seconds": 3600, "premium": 0.01, "return_decimal_places": 4,
}
POLICIES = (
    ("end_to_end_wallet_clock_policy", "wallet_close_ts"),
    ("wallet_rank_common_admissibility_policy", "common_res_ts"),
)
TRADE_COLUMNS = [
    "event_id", "trade_ts", "ranking_ts", "unit", "asset", "conditionId",
    "outcome_side", "store_status", "common_res_ts", "wallet_close_ts", "outcome",
]
FILE_SCHEMAS = {
    "clock_backfill_quotes_v1": {
        "encoding": "gzip-jsonl",
        "required": ["sequence", "store_event_id", "event_key_sha256", "quote"],
        "coverage": "Exactly every originally unavailable candidate reaching quote lookup under either clock.",
    },
    "wallet_clock_inputs_v1": {
        "encoding": "json", "schema_version": 1,
        "required": ["schema_version", "parameters", "window", "units", "common_scores",
                     "wallet_scores", "calendar", "trades", "supported_slots", "quotes"],
        "child_files": "Every child path must be in the bundle SHA-256 manifest.",
    },
    "clock_score_series_v1": {
        "encoding": "gzip-jsonl", "columns": ["timestamp", "unit", "squared_price_gap"],
        "order": "Timestamp nondecreasing; equal-time source order is retained, not sorted by loss.",
    },
    "clock_units_v1": {
        "encoding": "json", "row": ["unit", "wallet_tie_key"],
        "order": "Original wallet-address lexical order; unit integers alone do not define ties.",
    },
    "clock_calendar_v1": {
        "encoding": "gzip-jsonl", "row": ["utc_day", "ranking_ts"],
        "definition": "First processed complete-wallet trade in that day, including non-BUY trades.",
    },
    "clock_trade_union_v1": {
        "encoding": "gzip-jsonl", "columns": TRADE_COLUMNS,
        "order": "trade_ts, then original event_id",
        "scope": "BUY rows for the union of the two fixed ranking plans; not a full-cohort raw tape.",
    },
    "clock_supported_slots_v1": {
        "encoding": "gzip-jsonl", "row": ["utc_day", "unit"],
        "coverage": "Exactly the union of common-clock and wallet-clock selected unit-days, including zero-BUY slots.",
    },
    "clock_policy_quote_calls_v1": {
        "encoding": "gzip-jsonl",
        "required": ["policy", "ordinal", "event_id", "asset", "conditionId", "target", "quote"],
        "order": "Recovered policy order, then original lookup-call order within policy.",
        "status": ["available", "no_observation", "unavailable"],
        "semantics": "A recorded unavailable response is not a known empty response. An absent input row is fatal.",
    },
}
COMPONENTS = {
    "clock_backfill": {
        "dependencies": ["candidate"],
        "required_roles": ["candidate_facts", "clock_backfill_quotes"],
        "scope": "Recompute the complete A1 clock comparison from original candidate/reference facts and recorded additional quote observations. No live query or raw-reference rejoin.",
        "schemas": {"clock_backfill_quotes": "clock_backfill_quotes_v1"},
    },
    "wallet_clock": {
        "dependencies": [],
        "required_roles": ["wallet_clock_inputs"],
        "scope": "Recompute A2 daily rankings, candidate overlap, and wallet/common admissibility policies from ordered score observations, a fixed-plan supported BUY tape, and observed case-specific quote calls. Common condition payout/usability is retained.",
        "schemas": {"wallet_clock_inputs": "wallet_clock_inputs_v1"},
    },
}
REFERENCE_FILES = {
    "clock_backfill": [
        "rsos_investigations_20261025/investigation_a1_backfilled_candidate_clock.json",
        "leader_price_floor_a1_clock_20261119.json",
    ],
    "wallet_clock": [
        "rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json",
        "leader_price_floor_a2_wallet_clock_20261119.json",
    ],
}


def integer(value, label, *, positive=False):
    if type(value) is not int or (positive and value <= 0):
        invalid(f"{label} must be an {'positive ' if positive else ''}integer")
    return value


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        invalid(f"{label} must be a finite number")
    return value


def validate_quote(quote):
    if not isinstance(quote, dict) or quote.get("status") not in {
        "available", "no_observation", "unavailable",
    }:
        invalid("unknown recorded clock-quote status")
    if quote["status"] == "available":
        integer(quote.get("timestamp"), "quote timestamp", positive=True)
        if "price" not in quote or quote.get("source") not in ("history", "trades"):
            invalid("available clock quote lacks a recorded price/source")
        if quote["price"] is None:
            if not quote.get("invalid_price"):
                invalid("null available price lacks an explicit invalid-price observation")
        else:
            number(quote["price"], "recorded quote price")
    elif quote["status"] == "unavailable" and not quote.get("missing_keys"):
        invalid("unavailable quote lacks recorded missing-input identifiers")
    return quote


def needs_backfill(row):
    """Exact pre-lookup schedule from recovered event 2246, not a row-count gate."""
    if row["quote"]["status"] != "unavailable":
        return False
    for field in ("reference_resolution_ts", "wallet_close_ts"):
        end = row[field]
        if (end is not None and row["score_resolution_ts"] < row["ranking_ts"]
                <= row["trade_ts"] < row["entry_ts"] < end):
            return True
    return False


def apply_backfill(evidence, updates):
    rows = evidence.get("candidates")
    if not isinstance(rows, list) or not rows:
        invalid("A1 requires nonempty original candidate facts")
    by_sequence = {}
    for update in updates:
        sequence = integer(update.get("sequence"), "A1 quote sequence", positive=True)
        if sequence in by_sequence:
            invalid("duplicate A1 quote observation")
        validate_quote(update.get("quote"))
        by_sequence[sequence] = update
    actual = copy.deepcopy(evidence)
    needed = set()
    previous = None
    for sequence, row in enumerate(actual["candidates"], 1):
        if row.get("sequence") != sequence:
            invalid("A1 candidate sequence is not original consecutive source order")
        stamp = (integer(row["trade_ts"], "A1 action time"),
                 integer(row["store_event_id"], "A1 event id", positive=True))
        if previous is not None and stamp <= previous:
            invalid("A1 candidates are not in trade_ts/event_id order")
        previous = stamp
        validate_quote(row["quote"])
        if not needs_backfill(row):
            continue
        needed.add(sequence)
        if sequence not in by_sequence:
            invalid(f"missing recorded A1 quote observation for candidate {sequence}")
        update = by_sequence[sequence]
        if (update.get("store_event_id") != row["store_event_id"]
                or update.get("event_key_sha256") != row["event_key_sha256"]):
            invalid("A1 quote observation does not match the candidate identity")
        row["quote"] = copy.deepcopy(update["quote"])
    if needed != set(by_sequence):
        invalid("A1 quote file contains observations outside the recovered lookup schedule")
    return actual


def input_records(bundle, names):
    return [{"path": name, "bytes": bundle.declared(name).stat().st_size,
             "sha256": sha256(bundle.declared(name))} for name in names]


def clock_backfill(bundle, metrics, out):
    from analysis.studies.d1_rebuild.candidate_clock_audit import summarize
    from analysis.studies.d1_rebuild.leader_price_floor_audit import summarize_a1_clock_floor
    base = read_json(bundle.role("candidate_facts"))
    enriched = apply_backfill(base, json_lines(bundle.role("clock_backfill_quotes")))
    result = summarize(enriched)
    target = metrics / REFERENCE_FILES["clock_backfill"][0]
    write_json(target, result)
    floor_target = metrics / REFERENCE_FILES["clock_backfill"][1]
    write_json(floor_target, summarize_a1_clock_floor(enriched, premium=PARAMETERS["premium"]))
    directory = out / "analysis/clock_replay"
    write_json(directory / "a1_candidate_facts.json.gz", enriched)
    write_json(directory / "a1_provenance.json", {
        "schema_version": 1, "producer_sha256": sha256(Path(__file__)),
        "candidate_instrument_sha256": sha256(
            ROOT / "analysis/studies/d1_rebuild/candidate_clock_audit.py"),
        "input_sha256": {
            "candidate_facts": sha256(bundle.role("candidate_facts")),
            "clock_backfill_quotes": sha256(bundle.role("clock_backfill_quotes")),
        },
        "output_sha256": sha256(target),
        "scope": COMPONENTS["clock_backfill"]["scope"],
    })
    return {"quote_observations": sum(needs_backfill(row) for row in base["candidates"]),
            "candidate_records": len(enriched["candidates"])}


def load_units(path):
    rows = read_json(path)
    if not isinstance(rows, list) or not rows:
        invalid("wallet clock requires a nonempty unit roster")
    units, previous = {}, None
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            invalid("incompatible clock-unit row")
        unit, wallet = row
        integer(unit, "clock unit", positive=True)
        if (unit in units or not isinstance(wallet, str) or not wallet or wallet != wallet.lower()
                or (previous is not None and wallet <= previous)):
            invalid("clock units must be unique and in original lexical wallet order")
        units[unit], previous = wallet, wallet
    return units


def load_calendar(path, window):
    calendar, previous = [], None
    for row in json_lines(path):
        if not isinstance(row, list) or len(row) != 2:
            invalid("incompatible clock-calendar row")
        day, stamp = row
        integer(day, "UTC day")
        integer(stamp, "ranking timestamp", positive=True)
        if (stamp // DAY != day or not window["start_ts"] <= stamp <= window["end_ts"]
                or (previous is not None and day <= previous)):
            invalid("clock calendar is unordered or outside its declared window")
        calendar.append((day, stamp))
        previous = day
    if not calendar:
        invalid("empty clock calendar")
    return calendar


def load_scores(path, units, window):
    series = {unit: (array("q"), array("d")) for unit in units}
    previous = None
    count = 0
    for row in json_lines(path):
        if not isinstance(row, list) or len(row) != 3:
            invalid("incompatible clock score row")
        stamp, unit, loss = row
        integer(stamp, "score timestamp", positive=True)
        integer(unit, "score unit", positive=True)
        number(loss, "squared price gap")
        if (unit not in units or loss < 0 or not window["score_since_ts"] <= stamp < window["end_ts"]
                or (previous is not None and stamp < previous)):
            invalid("clock score stream has invalid unit/window/loss or changed source order")
        times, losses = series[unit]
        times.append(stamp)
        losses.append(loss)
        previous = stamp
        count += 1
    if not count:
        invalid("empty clock score stream")
    return series


def top_units(series, units, stamp):
    scored = []
    cutoff = stamp - PARAMETERS["lookback_days"] * DAY
    for unit, wallet in units.items():
        times, losses = series[unit]
        left, right = bisect_left(times, cutoff), bisect_left(times, stamp)
        count = right - left
        if count >= PARAMETERS["minimum_resolutions"]:
            # Keep recovered Python sum semantics and per-unit source order.
            scored.append((sum(losses[left:right]) / count, wallet, unit))
    scored.sort()
    return [unit for _, _, unit in scored[:PARAMETERS["top_k"]]]


def rank_days(common, wallet, units, calendar):
    days = []
    for day, stamp in calendar:
        left, right = top_units(common, units, stamp), top_units(wallet, units, stamp)
        a, b = set(left), set(right)
        days.append({
            "day": day, "ranking_ts": stamp, "common_units": left, "wallet_units": right,
            "jaccard": len(a & b) / len(a | b) if a | b else 1.0,
            "order_or_set_changed": left != right,
        })
    return days


def trade_from_row(row, units, calendar, window):
    if not isinstance(row, list) or len(row) != len(TRADE_COLUMNS):
        invalid("incompatible clock BUY-union row")
    item = dict(zip(TRADE_COLUMNS, row))
    for field in ("event_id", "trade_ts", "ranking_ts", "unit", "store_status"):
        integer(item[field], field, positive=field != "store_status")
    if item["unit"] not in units or item["store_status"] not in (0, 1, 2, 3):
        invalid("unknown clock trade unit/status")
    day = item["trade_ts"] // DAY
    if (day not in calendar or item["ranking_ts"] != calendar[day]
            or not item["ranking_ts"] <= item["trade_ts"] <= window["end_ts"]
            or item["trade_ts"] < window["start_ts"]):
        invalid("clock trade lies outside its declared calendar/window")
    for field in ("asset", "conditionId", "outcome_side"):
        if not isinstance(item[field], str) or not item[field]:
            invalid(f"clock trade requires a recorded {field}")
    for field in ("common_res_ts", "wallet_close_ts"):
        if item[field] is not None:
            integer(item[field], field, positive=True)
    if item["store_status"] == 3 and (
        isinstance(item["outcome"], bool) or item["outcome"] not in (0., 1.)
        or item["common_res_ts"] is None
    ):
        invalid("usable common-condition trade lacks its binary payout/clock")
    return item


def load_trade_union(path, units, calendar, window, supported):
    result, identities, previous = [], set(), None
    for row in json_lines(path):
        item = trade_from_row(row, units, calendar, window)
        order = item["trade_ts"], item["event_id"]
        if (item["event_id"] in identities or (previous is not None and order <= previous)
                or (item["trade_ts"] // DAY, item["unit"]) not in supported):
            invalid("clock BUY union has duplicate/unordered/unsupported source events")
        result.append(item)
        identities.add(item["event_id"])
        previous = order
    if not result:
        invalid("empty supported clock BUY union")
    return result


def potential_lookup(row, clock):
    end = row[clock]
    target = row["trade_ts"] + PARAMETERS["delay_seconds"]
    return (end is not None and row["store_status"] == 3
            and row["ranking_ts"] <= row["trade_ts"] < target < end)


def quote_admissible(row, clock, quote):
    if quote["status"] != "available" or quote["price"] is None:
        return False
    target = row["trade_ts"] + PARAMETERS["delay_seconds"]
    return target <= quote["timestamp"] < row[clock] and 0. <= quote["price"] <= .99


class PolicyQuoteTape:
    def __init__(self, rows):
        self.rows = {policy: [] for policy, _ in POLICIES}
        self.offset = {policy: 0 for policy, _ in POLICIES}
        seen, previous_policy = set(), -1
        order = {policy: index for index, (policy, _) in enumerate(POLICIES)}
        for row in rows:
            policy = row.get("policy")
            if policy not in self.rows or order[policy] < previous_policy:
                invalid("unknown or reordered clock quote-policy case")
            previous_policy = order[policy]
            ordinal = integer(row.get("ordinal"), "policy quote ordinal", positive=True)
            event = integer(row.get("event_id"), "policy quote event", positive=True)
            if ordinal != len(self.rows[policy]) + 1 or (policy, event) in seen:
                invalid("duplicate or nonconsecutive policy quote call")
            validate_quote(row.get("quote"))
            self.rows[policy].append(row)
            seen.add((policy, event))

    def lookup(self, policy, row):
        index = self.offset[policy]
        if index >= len(self.rows[policy]):
            invalid(f"required recorded quote call missing: {policy} event {row['event_id']}")
        observation = self.rows[policy][index]
        if (observation["event_id"] != row["event_id"]
                or observation.get("asset") != row["asset"]
                or observation.get("conditionId") != row["conditionId"]
                or observation.get("target") != row["trade_ts"] + PARAMETERS["delay_seconds"]):
            invalid("recorded policy quote call does not match source candidate order/identity")
        self.offset[policy] += 1
        return observation["quote"]

    def finish(self, policy):
        if self.offset[policy] != len(self.rows[policy]):
            invalid(f"unused quote calls in {policy}; candidate/cap path is incompatible")


def policy_path(candidates, policy, clock, quotes, decision=None, accepted_rows_out=None):
    """Recovered A2: only accepted fills consume each path's independent cap."""
    seen, accepted = set(), []
    quote_statuses = Counter()
    for row in candidates:
        key = row["unit"], row["conditionId"], row["outcome_side"]
        if key in seen:
            status, quote = "suppressed", None
        elif not potential_lookup(row, clock):
            status, quote = "clock_or_common_status_not_admissible", None
        else:
            quote = quotes.lookup(policy, row)
            quote_statuses[quote["status"]] += 1
            if quote["status"] != "available":
                status = "recorded_" + quote["status"]
            elif not quote_admissible(row, clock, quote):
                status = "quote_not_admissible"
            else:
                status = "accepted"
                seen.add(key)
                value = round((row["outcome"] / (quote["price"] + .01) - 1.) * 100., 4)
                accepted.append({"unit": row["unit"], "source": quote["source"], "return_pct": value})
                if accepted_rows_out is not None:
                    accepted_rows_out.append({
                        "event_id": row["event_id"], "unit": row["unit"],
                        "source": quote["source"], "mid": float(quote["price"]),
                        "payout": float(row["outcome"]), "action_ts": row["trade_ts"],
                        "observation_ts": quote["timestamp"], "resolution_ts": row[clock],
                        "return_pct": value,
                    })
        if decision:
            decision({"policy": policy, "event_id": row["event_id"], "first_exit": status,
                      "quote_status": quote["status"] if quote is not None else None})
    quotes.finish(policy)
    direct = [row for row in accepted if row["source"] == "history"]
    if not accepted or not direct:
        invalid(f"{policy} has no accepted/direct follows; recovered mean estimator is undefined")
    return {
        "raw_accepted": len(accepted), "direct_accepted": len(direct),
        "raw_mean_pct": statistics.fmean(row["return_pct"] for row in accepted),
        "direct_mean_pct": statistics.fmean(row["return_pct"] for row in direct),
        "leaders": len({row["unit"] for row in direct}),
    }, dict(quote_statuses)


def _gzip_writer(path):
    """Small context manager, retaining row order without buffering evidence."""
    from contextlib import contextmanager

    @contextmanager
    def writer():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as raw:
            with gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as zipped:
                def append(row):
                    zipped.write((json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode())
                yield append
    return writer()


def wallet_clock(bundle, metrics, out):
    index_path = bundle.role("wallet_clock_inputs")
    index = read_json(index_path)
    if type(index.get("schema_version")) is not int or index["schema_version"] != 1:
        invalid("unsupported wallet-clock input schema")
    if index.get("parameters") != PARAMETERS:
        invalid("wallet-clock inputs use different fixed parameters")
    window = index["window"]
    if set(window) != {"start_ts", "end_ts", "score_since_ts"}:
        invalid("wallet-clock input window is incomplete")
    for field, value in window.items():
        integer(value, field, positive=True)
    if not window["score_since_ts"] <= window["start_ts"] <= window["end_ts"]:
        invalid("invalid clock input window")
    names = [index[field] for field in (
        "units", "common_scores", "wallet_scores", "calendar", "trades", "supported_slots", "quotes")]
    paths = {field: bundle.declared(index[field]) for field in (
        "units", "common_scores", "wallet_scores", "calendar", "trades", "supported_slots", "quotes")}
    units = load_units(paths["units"])
    calendar = load_calendar(paths["calendar"], window)
    common = load_scores(paths["common_scores"], units, window)
    wallet = load_scores(paths["wallet_scores"], units, window)
    daily = rank_days(common, wallet, units, calendar)
    expected_support = {(row["day"], unit) for row in daily
                        for field in ("common_units", "wallet_units") for unit in row[field]}
    support_rows = list(json_lines(paths["supported_slots"]))
    if any(not isinstance(row, list) or len(row) != 2 for row in support_rows):
        invalid("invalid clock supported-slot row")
    support = {tuple(row) for row in support_rows}
    if len(support) != len(support_rows) or support != expected_support:
        invalid("recomputed rankings differ from declared BUY-tape support")
    trades = load_trade_union(paths["trades"], units, dict(calendar), window, support)
    common_slots = {(row["day"], unit) for row in daily for unit in row["common_units"]}
    wallet_slots = {(row["day"], unit) for row in daily for unit in row["wallet_units"]}
    common_ids = {row["event_id"] for row in trades
                  if (row["trade_ts"] // DAY, row["unit"]) in common_slots}
    wallet_candidates = [row for row in trades
                         if (row["trade_ts"] // DAY, row["unit"]) in wallet_slots]
    wallet_ids = {row["event_id"] for row in wallet_candidates}
    union = common_ids | wallet_ids
    result = {
        "n_days": len(daily),
        "days_with_changed_top10_order_or_set": sum(row["order_or_set_changed"] for row in daily),
        "mean_daily_top10_jaccard": statistics.fmean(row["jaccard"] for row in daily),
        "min_daily_top10_jaccard": min(row["jaccard"] for row in daily),
        "common_selected_buy_candidates": len(common_ids),
        "wallet_rank_selected_buy_candidates": len(wallet_ids),
        "candidate_intersection": len(common_ids & wallet_ids),
        "candidate_union": len(union),
        "candidate_only_common_rank": len(common_ids - wallet_ids),
        "candidate_only_wallet_rank": len(wallet_ids - common_ids),
        "candidate_jaccard": len(common_ids & wallet_ids) / len(union) if union else 1.,
        "distinct_top10_wallets_common": len({unit for row in daily for unit in row["common_units"]}),
        "distinct_top10_wallets_wallet_clock": len({unit for row in daily for unit in row["wallet_units"]}),
    }
    quotes = PolicyQuoteTape(json_lines(paths["quotes"]))
    directory = out / "analysis/clock_replay"
    quality = {}
    accepted_by_policy = {}
    with _gzip_writer(directory / "a2_policy_decisions.jsonl.gz") as append:
        for policy, clock in POLICIES:
            accepted_rows = []
            result[policy], quality[policy] = policy_path(
                wallet_candidates, policy, clock, quotes, append, accepted_rows)
            accepted_by_policy[policy] = accepted_rows
    with _gzip_writer(directory / "a2_daily_rankings.jsonl.gz") as append:
        for row in daily:
            append(row)
    target = metrics / REFERENCE_FILES["wallet_clock"][0]
    write_json(target, result)
    if "expansion_prospective60" in getattr(bundle, "roles", {}):
        from analysis.studies.d1_rebuild.leader_price_floor_audit import summarize_a2_accepted_floor
        exp_index = read_json(bundle.role("expansion_prospective60"))
        leader_prices = {
            int(row[0]): float(row[8])
            for row in json_lines(bundle.declared(exp_index["trades"]))
        }
        floor_target = metrics / REFERENCE_FILES["wallet_clock"][1]
        write_json(floor_target, summarize_a2_accepted_floor(
            accepted_by_policy, leader_prices, premium=PARAMETERS["premium"]))
    write_json(directory / "a2_provenance.json", {
        "schema_version": 1, "producer_sha256": sha256(Path(__file__)),
        "input_index_sha256": sha256(index_path), "inputs": input_records(bundle, names),
        "parameters": PARAMETERS, "observed_quote_statuses": quality,
        "unavailable_policy": "Recorded unavailable and known empty outcomes remain distinct. Both skip acceptance without consuming cap, exactly as recovered A2; missing input calls abort.",
        "output_sha256": sha256(target), "scope": COMPONENTS["wallet_clock"]["scope"],
    })
    return {"calendar_days": len(daily), "buy_union_rows": len(trades),
            "wallet_ranked_candidates": len(wallet_candidates), "quote_statuses": quality}


RUNNERS = {"clock_backfill": clock_backfill, "wallet_clock": wallet_clock}
