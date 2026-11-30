"""Audit post-ranking clock substitution before final candidate acceptance."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import math
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

import ijson

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key, load_trades
from analysis.studies.d1_rebuild.leader_inference_audit import sha256_file
from analysis.studies.d1_rebuild.oos_sqlite_study import load_condition_records, stream_days
from analysis.studies.d1_rebuild.price_history_client import PriceHistoryClient
from analysis.studies.d1_rebuild.protocol_validation_audit import FollowRecord
from analysis.studies.d1_rebuild.schema_baseline_audit import schema_failures
from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome

logger = logging.getLogger("candidate_clock")
SPEC = ROOT / "docs/research/paper_copy_trading/submission/CANDIDATE_CLOCK_SPEC_20261025.json"
SPEC_SHA256 = "1495f5962212b1249023a81ed7fb46d4266cb9b365596b605057242c09ffa21b"
EVENT_STORE = Path("analysis/data/oos_event_store_60d_v1.sqlite")
CONDITION_STORE = Path("analysis/data/condition_resolution_map_v2.sqlite")
LEDGER = Path("analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz")


def canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def positive_integer(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if result > 0 and str(result) == str(value) else None


def outcome_index(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if result >= 0 and str(result) == str(value) else None


class CacheUnavailable(FileNotFoundError):
    pass


class ArchivedQuotes(PriceHistoryClient):
    def __init__(self, roots: list[Path]):
        if len(roots) != 2 or any(not root.is_dir() for root in roots):
            raise ValueError("supply the two frozen cache roots in specification order")
        super().__init__(
            cache_dir=str(roots[0] / "analysis/data/price_history"),
            trades_cache_dir=str(roots[0] / "analysis/data/market_trades"),
        )
        self.offline = True
        self.roots = roots
        self.records = {}
        self.decoded = {}
        self.used = set()
        self.query_cache = {}

    def read_archived(self, kind: str, key: str):
        identity = (kind, key)
        if identity not in self.decoded:
            copies = []
            for role, root in enumerate(self.roots):
                stem = root / "analysis/data" / kind / key
                path = Path(str(stem) + ".gz") if Path(str(stem) + ".gz").is_file() else stem
                if not path.is_file():
                    continue
                if path.is_symlink():
                    raise ValueError(f"cache source must be a materialized file: {path}")
                opener = gzip.open if path.suffix == ".gz" else open
                with opener(path, "rt", encoding="utf-8") as handle:
                    payload = json.load(handle)
                if not isinstance(payload, list):
                    raise ValueError(f"unexpected archived quote schema: {path}")
                cache_id = f"root{role}:{kind}/{path.name}"
                record = {
                    "cache_id": cache_id, "root_role": role,
                    "path": f"analysis/data/{kind}/{path.name}",
                    "bytes": path.stat().st_size, "sha256": sha256_file(path),
                    "decoded_sha256": canonical_hash(payload),
                }
                self.records[cache_id] = record
                copies.append((cache_id, payload, record["decoded_sha256"]))
            if not copies:
                raise CacheUnavailable(f"{kind}/{key}")
            if len({row[2] for row in copies}) != 1:
                raise ValueError(f"conflicting archived contents for {kind}/{key}")
            self.decoded[identity] = copies[0][:2]
        cache_id, payload = self.decoded[identity]
        self.used.add(cache_id)
        return payload

    def _fetch_window(self, asset, start_ts, end_ts):
        return self.read_archived(
            "price_history", Path(self._cache_path(asset, start_ts, end_ts)).name,
        )

    def _fetch_trades_for_market(self, market_id):
        return self.read_archived("market_trades", Path(self._trades_cache_path(market_id)).name)

    def lookup(self, asset: str, condition: str, target: int) -> dict:
        key = (asset, condition, target)
        if key in self.query_cache:
            return self.query_cache[key]
        self.used = set()
        required = [
            Path(self._cache_path(asset, start, end)).name
            for start, end in self._history_windows(target, target + 7 * 86400)
        ]
        missing = []
        for name in required:
            try:
                self.read_archived("price_history", name)
            except CacheUnavailable:
                missing.append(f"price_history/{name}")
        observation = None
        if not missing:
            try:
                observation = self.get_price_at(asset, target, condition_id=condition)
            except CacheUnavailable as error:
                missing.append(str(error))
        result = {
            "status": "unavailable" if missing else "no_observation" if observation is None else "available",
            "required_history_keys": required, "missing_keys": missing,
            "used_cache_ids": sorted(self.used),
        }
        if observation is not None:
            timestamp = positive_integer(observation["t"])
            if timestamp is None:
                raise ValueError("archived quote timestamp is not a positive integer")
            price = float(observation["p"])
            result.update({
                "timestamp": timestamp, "price": price if math.isfinite(price) else None,
                "invalid_price": None if math.isfinite(price) else str(price),
                "source": observation["source"],
            })
        self.query_cache[key] = result
        return result


def extract_frame(path: Path) -> tuple[list[dict], dict[str, Path]]:
    frame = []
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        sources = dict(connection.execute(
            "SELECT wallet,artifact FROM source_wallets WHERE complete=1 ORDER BY wallet"
        ))
        units = dict(connection.execute(
            "SELECT wallet,wallet_id FROM source_wallets WHERE complete=1"
        ))
        resolutions = iter(connection.execute(
            """SELECT r.resolution_ts,w.wallet,r.brier
               FROM resolution_events r JOIN source_wallets w USING(wallet_id)
               WHERE w.complete=1 ORDER BY r.resolution_ts,r.resolution_id"""
        ))
        following = next(resolutions, None)
        trailing = defaultdict(deque)
        cursor = connection.execute(
            """SELECT t.ts,w.wallet,t.asset,t.condition_id,t.outcome_side,t.side,
                      t.leader_price,t.leader_size,t.resolution_status,t.resolution_ts,
                      t.outcome,t.clock_source,t.event_id
               FROM trade_events t JOIN source_wallets w USING(wallet_id)
               WHERE w.complete=1 ORDER BY t.ts,t.event_id"""
        )
        for day, rows in enumerate(stream_days(cursor), 1):
            rank_time = int(rows[0][0])
            while following and following[0] < rank_time:
                trailing[following[1]].append((following[0], following[2]))
                following = next(resolutions, None)
            ranked = []
            for wallet, scores in trailing.items():
                while scores and scores[0][0] < rank_time - 90 * 86400:
                    scores.popleft()
                if len(scores) >= 10:
                    ranked.append((sum(row[1] for row in scores) / len(scores), wallet))
            leaders = {wallet for _, wallet in sorted(ranked)[:10]}
            for row in rows:
                if row[5] != "BUY" or row[1] not in leaders:
                    continue
                frame.append({
                    "sequence": len(frame) + 1, "store_event_id": row[12],
                    "ranking_ts": rank_time, "trade_ts": row[0], "entry_ts": row[0] + 3600,
                    "leader_unit": units[row[1]], "conditionId": row[3],
                    "asset": row[2], "outcome_side": row[4], "side": row[5],
                    "leader_price": row[6], "leader_size": row[7],
                    "store_status": row[8], "store_resolution_ts": row[9],
                    "store_outcome": row[10], "clock_source": row[11],
                    "score_resolution_ts": trailing[row[1]][-1][0],
                    "score_position_count": len(trailing[row[1]]),
                    "event_key_sha256": canonical_hash((row[0], row[1].lower(), row[3], row[4])),
                    "_wallet": row[1],
                })
            logger.info("Candidate frame day=%d cumulative_selected_buys=%d", day, len(frame))
    return frame, {wallet: Path(value) for wallet, value in sources.items()}


def raw_trade_key(row: dict) -> tuple:
    return (int(row["timestamp"]), str(row["conditionId"]).lower(), str(row["asset"]),
            str(row.get("outcome", "")), str(row["side"]).upper(),
            float(row["price"]), float(row["size"]))


def frame_trade_key(row: dict) -> tuple:
    return (row["trade_ts"], row["conditionId"].lower(), row["asset"],
            row["outcome_side"], row["side"], row["leader_price"], row["leader_size"])


def contained_source_path(data_root: Path, stored: Path) -> Path:
    text = str(stored).replace("\\", "/")
    if "/analysis/" in text and (text.startswith("/") or stored.is_absolute() or (len(text) > 2 and text[1:3] == ":/")):
        relative = Path("analysis") / text.split("/analysis/", 1)[1]
    else:
        relative = Path(text)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"raw source is not a contained analysis path: {stored}")
    resolved = (data_root / relative).resolve()
    if not resolved.is_relative_to(data_root.resolve()):
        raise ValueError("raw source symlink escapes the supplied data root")
    return resolved


def attach_raw_references(frame: list[dict], sources: dict[str, Path], data_root: Path,
                          condition_path: Path) -> list[dict]:
    by_wallet = defaultdict(list)
    for row in frame:
        by_wallet[row["_wallet"]].append(row)
    input_records = []
    with sqlite3.connect(condition_path.as_uri() + "?mode=ro", uri=True) as connection:
        references = load_condition_records(connection, {row["conditionId"] for row in frame})
    for number, (wallet, rows) in enumerate(sorted(by_wallet.items()), 1):
        path = contained_source_path(data_root, sources[wallet])
        if not path.is_file():
            raise FileNotFoundError(path)
        input_records.append({
            "path": path.relative_to(data_root).as_posix(),
            "sha256": sha256_file(path), "bytes": path.stat().st_size,
        })
        wanted = {frame_trade_key(row) for row in rows}
        matched = defaultdict(list)
        closes = defaultdict(set)
        close_rows = Counter()
        invalid = Counter()
        with gzip.open(path, "rb") as handle:
            for trade in ijson.items(handle, "trades.item", use_float=True):
                key = raw_trade_key(trade)
                if key in wanted:
                    index = outcome_index(trade.get("outcomeIndex"))
                    matched[key].append((str(trade["side"]).upper(), index))
        sides = {(row["conditionId"].lower(), row["outcome_side"]) for row in rows}
        with gzip.open(path, "rb") as handle:
            for position in ijson.items(handle, "closed_positions.item", use_float=True):
                key = (str(position["conditionId"]).lower(), str(position.get("outcome", "")))
                if key not in sides:
                    continue
                close_rows[key] += 1
                timestamp = positive_integer(position.get("timestamp"))
                if timestamp is None:
                    invalid[key] += 1
                else:
                    closes[key].add(timestamp)
        for row in rows:
            identities = set(matched[frame_trade_key(row)])
            side_key = (row["conditionId"].lower(), row["outcome_side"])
            times = sorted(closes[side_key])
            row.update({
                "raw_match_count": len(matched[frame_trade_key(row)]),
                "raw_identity_count": len(identities),
                "raw_action_unique": len(identities) == 1,
                "raw_index": next(iter(identities))[1] if len(identities) == 1 else None,
                "wallet_close_times": times, "invalid_wallet_clock_rows": invalid[side_key],
                "wallet_close_record_count": close_rows[side_key],
                "wallet_close_ts": times[0] if len(times) == 1 and not invalid[side_key] else None,
            })
            reference = references.get(row["conditionId"])
            row["reference_resolution_ts"] = reference["resolution_ts"] if reference else None
            row["reference_payouts"] = reference["outcomes_by_index"] if reference else None
            if not reference or not reference["usable_for_simulation"]:
                row["reference_join"] = "unavailable"
            elif not row["raw_action_unique"] or row["raw_index"] is None:
                row["reference_join"] = "ambiguous_raw_action"
            else:
                payout = _condition_outcome(reference, row["outcome_side"], row["raw_index"])
                row["reference_join"] = (
                    "verified" if payout is not None and row["store_status"] == 3
                    and payout == row["store_outcome"]
                    and reference["resolution_ts"] == row["store_resolution_ts"]
                    and sorted(reference["outcomes_by_index"]) == [0.0, 1.0]
                    else "inconsistent"
                )
            del row["_wallet"]
        logger.info("Raw candidate references wallets=%d/%d candidates=%d",
                    number, len(by_wallet), len(rows))
    return input_records


def record_decision(row: dict, clock: str, check: str = "shared") -> bool | None:
    if check in {"shared", "reference"} and row["store_status"] != 3:
        return False
    resolution = row["wallet_close_ts"] if clock == "wallet" else row["reference_resolution_ts"]
    if resolution is None:
        return None
    if not (row["score_resolution_ts"] < row["ranking_ts"] <= row["trade_ts"]
            < row["entry_ts"] < resolution):
        return False
    quote = row["quote"]
    if quote["status"] == "unavailable":
        return None
    if quote["status"] == "no_observation":
        return False
    observed = quote["timestamp"]
    if not row["entry_ts"] <= observed < resolution:
        return False
    if check == "timestamp":
        return True
    price = quote["price"]
    if price is None:
        return False
    record = FollowRecord(
        ranking_ts=row["ranking_ts"], score_resolution_ts=row["score_resolution_ts"],
        action_ts=row["trade_ts"], target_ts=row["entry_ts"], observation_ts=observed,
        reported_resolution_ts=resolution,
        common_resolution_ts=row["reference_resolution_ts"] or resolution,
        side=row["side"], outcome_label=row["outcome_side"],
        outcome_index=row["raw_index"],
        reported_outcome=row["store_outcome"],
        payouts=tuple(row["reference_payouts"] or ()),
        labels=("unused-a", "unused-b"), price=price,
    )
    # The raw label/index join is checked against the condition map separately.
    if schema_failures(record):
        return False
    if check == "schema":
        return True
    if row["reference_join"] != "verified":
        return False if row["reference_join"] == "inconsistent" else None
    if check == "reference":
        return resolution == row["reference_resolution_ts"]
    return True


def candidate_group(row: dict) -> str:
    left, right = record_decision(row, "common"), record_decision(row, "wallet")
    if left is None or right is None:
        return "ambiguous_reference"
    return "changed_decision" if left != right else "agreement"


def path_outcomes(rows: list[dict], clock: str) -> list[dict]:
    states = {}
    outcomes = []
    for row in rows:
        key = (row["leader_unit"], row["conditionId"], row["outcome_side"])
        state = states.get(key, "empty")
        decision = record_decision(row, clock)
        if state == "consumed":
            status = "suppressed"
        elif decision is False:
            status = "rejected"
        elif decision is None:
            status = "unknown_evidence"
            states[key] = "possibly_consumed"
        elif state == "possibly_consumed":
            status = "unknown_prior_cap"
            states[key] = "consumed"
        else:
            status = "accepted"
            states[key] = "consumed"
        outcomes.append({"sequence": row["sequence"], "status": status})
    return outcomes


def event_return(row: dict) -> float:
    return round(100 * (row["store_outcome"] / (row["quote"]["price"] + 0.01) - 1), 4)


def accepted_summary(rows: list[dict], outcomes: list[dict]) -> dict:
    accepted = [row for row, outcome in zip(rows, outcomes, strict=True)
                if outcome["status"] == "accepted"]
    direct = [row for row in accepted if row["quote"]["source"] == "history"]
    return {
        "statuses": dict(Counter(row["status"] for row in outcomes)),
        "accepted": len(accepted), "direct_history": len(direct),
        "mean_pct": statistics.fmean(map(event_return, accepted)) if accepted else None,
        "direct_mean_pct": statistics.fmean(map(event_return, direct)) if direct else None,
        "accepted_sequences": [row["sequence"] for row in accepted],
    }


def summarize(evidence: dict) -> dict:
    rows = evidence["candidates"]
    paired = [row for row in rows if all(record_decision(row, clock) is not None
                                        for clock in ("common", "wallet"))]
    full = {clock: accepted_summary(rows, path_outcomes(rows, clock))
            for clock in ("common", "wallet")}
    conditional = {clock: accepted_summary(paired, path_outcomes(paired, clock))
                   for clock in ("common", "wallet")}
    common_ids = set(conditional["common"]["accepted_sequences"])
    wallet_ids = set(conditional["wallet"]["accepted_sequences"])
    both = common_ids & wallet_ids
    conditional["overlap"] = {
        "both": len(both), "common_only": len(common_ids - wallet_ids),
        "wallet_only": len(wallet_ids - common_ids),
        "neither": len(paired) - len(common_ids | wallet_ids),
        "mean_difference_wallet_minus_common_pp": (
            conditional["wallet"]["mean_pct"] - conditional["common"]["mean_pct"]
            if common_ids and wallet_ids else None
        ),
    }
    conditional["composition"] = {}
    for name, indices in (("both", both), ("common_only", common_ids - wallet_ids),
                          ("wallet_only", wallet_ids - common_ids)):
        selected = [row for row in paired if row["sequence"] in indices]
        conditional["composition"][name] = {
            "n": len(selected),
            "mean_pct": statistics.fmean(map(event_return, selected)) if selected else None,
            "sum_return_pct": sum(map(event_return, selected)),
        }
    reference_results = {}
    for check in ("timestamp", "schema", "reference"):
        values = [record_decision(row, "wallet", check) for row in rows]
        reference_results[check] = {
            "accept": sum(value is True for value in values),
            "reject": sum(value is False for value in values),
            "unclassified": sum(value is None for value in values),
            "accepted_clock_differs_from_common": sum(
                value is True and row["reference_resolution_ts"] is not None
                and row["wallet_close_ts"] != row["reference_resolution_ts"]
                for row, value in zip(rows, values, strict=True)
            ),
        }
    accepted_ids = set(full["common"]["accepted_sequences"])
    actual = [
        row["event_key_sha256"] for row in rows
        if row["sequence"] in accepted_ids
    ]
    known = Counter(actual)
    frozen = Counter(evidence["frozen_selection"])
    if known - frozen:
        raise ValueError("known common-clock acceptance disagrees with the frozen ledger")
    full["common"]["known_accepts_match_frozen_in_order"] = actual == evidence["frozen_selection"]
    full["common"]["frozen_accepts_not_reproduced"] = sum((frozen - known).values())
    accepted_direct = [row for row in rows if row["sequence"] in accepted_ids
                       and row["quote"]["source"] == "history"]
    direct_clocks = Counter(
        "unique" if row["wallet_close_ts"] is not None else
        "missing" if row["wallet_close_record_count"] == 0 else
        "multiple" if len(row["wallet_close_times"]) > 1 else "invalid"
        for row in accepted_direct
    )
    for result in full.values():
        result["full_path_fully_classified"] = not any(
            result["statuses"].get(status, 0) for status in ("unknown_evidence", "unknown_prior_cap")
        )
    decision_table = Counter()
    for row in rows:
        values = tuple(record_decision(row, clock) for clock in ("common", "wallet"))
        decision_table["unclassified" if None in values else
                       f"{'accept' if values[0] else 'reject'}_common__"
                       f"{'accept' if values[1] else 'reject'}_wallet"] += 1
    return {
        "candidate_count": len(rows), "paired_known_candidate_count": len(paired),
        "raw_action_unique": sum(row["raw_action_unique"] for row in rows),
        "wallet_clock_unique": sum(row["wallet_close_ts"] is not None for row in rows),
        "wallet_clock_multiple": sum(len(row["wallet_close_times"]) > 1 for row in rows),
        "wallet_clock_no_matching_record": sum(row["wallet_close_record_count"] == 0 for row in rows),
        "wallet_clock_invalid": sum(row["invalid_wallet_clock_rows"] > 0 for row in rows),
        "reference_joins": dict(Counter(row["reference_join"] for row in rows)),
        "quote_coverage": dict(Counter(row["quote"]["status"] for row in rows)),
        "frozen_direct_clock_linkage": dict(direct_clocks),
        "record_decisions": dict(decision_table),
        "baseline_checks_on_wallet_representation": reference_results,
        "full_frame_paths": full, "supported_frame_paths": conditional,
        "supported_frame_scope": "Both pre-cap decisions known; excluded unknown candidates can alter the first accepted follow. Conditional means are not full-policy estimates.",
    }


def reference_sample(rows: list[dict], spec: dict) -> list[dict]:
    groups = spec["independent_reference_sample"]["groups_in_priority_order"]
    by_condition = defaultdict(list)
    for row in rows:
        by_condition[row["conditionId"]].append(row)
    eligible = defaultdict(list)
    for condition, candidates in by_condition.items():
        group = min((candidate_group(row) for row in candidates), key=groups.index)
        eligible[group].append((condition, candidates[0]))
    output = []
    for group in groups:
        selected = sorted(eligible[group], key=lambda value: hashlib.sha256(
            ("candidate-clock-20261025|" + value[0]).encode()).digest())[:10]
        for condition, row in selected:
            output.append({
                "group": group, "conditionId": condition,
                "sequence": row["sequence"],
                "resolution_ts": row["reference_resolution_ts"],
                "reference_payouts": row["reference_payouts"],
            })
    return output


def run(data_root: Path, cache_roots: list[Path], output: Path, spec_path: Path) -> dict:
    spec_bytes = spec_path.read_bytes()
    if hashlib.sha256(spec_bytes).hexdigest() != SPEC_SHA256:
        raise ValueError("candidate clock specification differs from the frozen design")
    spec = json.loads(spec_bytes)
    sources = []
    for relative in (EVENT_STORE, CONDITION_STORE, LEDGER):
        path = data_root / relative
        sources.append({"path": relative.as_posix(), "bytes": path.stat().st_size,
                        "sha256": sha256_file(path)})
    frame, paths = extract_frame((data_root / EVENT_STORE).resolve())
    if len(frame) != spec["frame"]["expected_selected_buy_candidates"]:
        raise ValueError(f"candidate frame count changed: {len(frame)}")
    raw_inputs = attach_raw_references(frame, paths, data_root, data_root / CONDITION_STORE)
    quotes = ArchivedQuotes(cache_roots)
    for index, row in enumerate(frame, 1):
        row["quote"] = quotes.lookup(row["asset"], row["conditionId"], row["entry_ts"])
        if index % 1000 == 0:
            logger.info("Archived quote lookup candidates=%d/%d distinct_queries=%d",
                        index, len(frame), len(quotes.query_cache))
    frozen = load_trades(data_root / LEDGER)
    if len(frozen) != spec["frame"]["expected_frozen_raw_accepts"]:
        raise ValueError("frozen accepted-event count changed")
    if sum(row["price_source"] == "oracle_history" for row in frozen) != spec["frame"]["expected_frozen_direct_history_accepts"]:
        raise ValueError("frozen direct-history count changed")
    evidence = {
        "schema_version": 1, "specification_sha256": SPEC_SHA256,
        "producer_sha256": sha256_file(Path(__file__)),
        "scope": "Minimized candidate facts for independent data-forward recomputation; original sources and exact cache hashes are separately recorded.",
        "frozen_selection": [canonical_hash(event_key(row)) for row in frozen],
        "candidates": frame,
    }
    result = summarize(evidence)
    evidence_path = output / "candidate_clock_evidence_20261025.json.gz"
    with evidence_path.open("wb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as handle:
            handle.write((json.dumps(evidence, separators=(",", ":"), allow_nan=False) + "\n").encode())
    selected = reference_sample(frame, spec)
    sample_path = output / "candidate_clock_reference_sample_20261025.json"
    sample_path.write_text(json.dumps({
        "specification_sha256": SPEC_SHA256,
        "evidence_path": evidence_path.relative_to(ROOT).as_posix(),
        "evidence_sha256": sha256_file(evidence_path), "sample": selected,
    }, indent=2) + "\n", encoding="utf-8")
    source_path = output / "candidate_clock_inputs_20261025.json"
    for record in [*sources, *raw_inputs]:
        if sha256_file(data_root / record["path"]) != record["sha256"]:
            raise ValueError(f"frozen source changed during candidate capture: {record['path']}")
    for record in quotes.records.values():
        if sha256_file(cache_roots[record["root_role"]] / record["path"]) != record["sha256"]:
            raise ValueError(f"archived quote changed during capture: {record['cache_id']}")
    source_path.write_text(json.dumps({
        "sources": sources, "raw_wallet_sources": raw_inputs,
        "inputs_reverified_after_capture": True,
        "quote_caches": list(quotes.records.values()),
        "cache_root_roles": spec["price_lookup"]["cache_roots"],
        "producers": [
            {"path": path.relative_to(ROOT).as_posix(), "sha256": sha256_file(path)}
            for path in (Path(__file__), Path(__file__).with_name("oos_sqlite_study.py"),
                         Path(__file__).with_name("price_history_client.py"),
                         Path(__file__).with_name("protocol_validation_audit.py"),
                         Path(__file__).with_name("schema_baseline_audit.py"),
                         Path(__file__).with_name("simulator_v2.py"))
        ],
    }, indent=2) + "\n", encoding="utf-8")
    return {
        "schema_version": 1, "run_status": "complete",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "analysis_status": spec["analysis_status"],
        "specification_sha256": SPEC_SHA256, "producer_sha256": sha256_file(Path(__file__)),
        "evidence": {"path": evidence_path.relative_to(ROOT).as_posix(), "bytes": evidence_path.stat().st_size,
                     "sha256": sha256_file(evidence_path)},
        "input_manifest": {"path": source_path.relative_to(ROOT).as_posix(), "sha256": sha256_file(source_path)},
        "reference_sample": {"path": sample_path.relative_to(ROOT).as_posix(), "sha256": sha256_file(sample_path),
                             "groups": dict(Counter(row["group"] for row in selected))},
        "results": result,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--cache-root", type=Path, action="append", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--spec", type=Path, default=SPEC)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = args.output_dir / "candidate_clock_audit_20261025.json"
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(args.output_dir / "candidate_clock_audit.log", encoding="utf-8")],
    )
    report.write_text(json.dumps({"run_status": "in_progress", "results": None}) + "\n", encoding="utf-8")
    result = run(args.data_root.resolve(), [path.resolve() for path in args.cache_root],
                 args.output_dir.resolve(), args.spec.resolve())
    report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    logger.info("Candidate clock audit completed: %s", json.dumps({
        key: result["results"][key] for key in
        ("candidate_count", "paired_known_candidate_count", "quote_coverage", "record_decisions")
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
