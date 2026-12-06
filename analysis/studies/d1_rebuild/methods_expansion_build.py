"""Build separate economic companions and an append-only prospective extension store."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
import threading
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.clients import gamma
from analysis.clients.polygon_resolution import (
    CTF_ADDRESS, CONDITION_RESOLUTION_TOPIC, PolygonResolutionClient, normalize_bytes32,
    decode_condition_resolution_log,
)
from analysis.clients.rate_limiter import RateLimiter
from analysis.collectors.condition_resolution_map import (
    build_condition_record, open_state_db, store_condition_records,
)
from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, canonical_hash, file_record, finite_float, read_json, readonly,
    require_disk, setup_logging, sha256_file, utc_now,
)
from analysis.studies.d1_rebuild.oos_sqlite_study import iter_chunks, load_condition_records, resolution_status
from analysis.studies.d1_rebuild.simulator_v2 import _condition_outcome
from analysis.studies.d1_rebuild.methods_expansion_evidence import root_array
from analysis.studies.d1_rebuild.methods_expansion_corpus import ready_capture

logger = logging.getLogger("methods_build")
BASELINE_END, END_150 = 1784678399, 1792454399


def source_path(root: Path, stored: str) -> Path:
    value = stored.replace("\\", "/")
    if "/analysis/" in value and (value.startswith("/") or value[1:3] == ":/"):
        value = "analysis/" + value.split("/analysis/", 1)[1]
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"source artifact is not contained: {stored}")
    return path


def economics_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS score_economics(
            resolution_id INTEGER PRIMARY KEY, wallet_id INTEGER NOT NULL,
            condition_id TEXT NOT NULL, asset TEXT NOT NULL,
            average_price REAL, pnl_usdc REAL, shares REAL, purchase_cost_proxy REAL,
            source_kind TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS completed_wallets(wallet_id INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL, sha256 TEXT NOT NULL, rows_matched INTEGER NOT NULL,
            missing_pnl_rows INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS economics_wallet ON score_economics(wallet_id);
    """)
    return connection


def match_key(timestamp, brier, won, roi) -> tuple:
    return int(timestamp), *(format(float(value), ".12g") for value in (brier, won, roi))


def build_economics(root: Path, arm: str, output: Path) -> dict:
    name = "historical_event_store_v2.sqlite" if arm == "historical" else "oos_event_store_60d_v1.sqlite"
    store = root / "analysis/data" / name
    with readonly(store) as source, readonly(root / "analysis/data/condition_resolution_map_v2.sqlite") as conditions:
        paths = source.execute(
            "SELECT wallet_id,artifact FROM source_wallets WHERE complete=1 ORDER BY wallet"
        ).fetchall()
        connection = economics_db(output)
        done = dict(connection.execute("SELECT wallet_id,sha256 FROM completed_wallets"))
        for index, (unit, stored) in enumerate(paths, 1):
            path = source_path(root, stored)
            digest = sha256_file(path)
            if unit in done:
                if done[unit] != digest:
                    raise ValueError("raw economic source changed since checkpoint")
                continue
            expected = defaultdict(deque)
            for identity, timestamp, brier, won, roi in source.execute(
                """SELECT resolution_id,resolution_ts,brier,won,return_per_dollar
                   FROM resolution_events WHERE wallet_id=? ORDER BY resolution_id""", (unit,),
            ):
                expected[match_key(timestamp, brier, won, roi)].append(identity)
            matched, missing_pnl = 0, 0
            inserts = []
            for chunk in iter_chunks(path, "closed_positions"):
                refs = load_condition_records(conditions, {
                    str(row["conditionId"]).lower() for row in chunk if row.get("conditionId")
                })
                for row in chunk:
                    condition = str(row.get("conditionId", "")).lower()
                    ref = refs.get(condition)
                    if not ref or not ref["usable_for_simulation"] or ref["resolution_ts"] is None:
                        continue
                    payout = _condition_outcome(ref, str(row.get("outcome", "")), row.get("outcomeIndex"))
                    if payout is None:
                        continue
                    try:
                        average = finite_float(row["avgPrice"], "avgPrice")
                        pnl = finite_float(row.get("realizedPnl", 0) or 0, "realizedPnl")
                        shares = finite_float(row.get("totalBought", 0) or 0, "totalBought")
                    except (KeyError, ValueError, TypeError):
                        continue
                    won = 1.0 if pnl > 0 else 0.0 if pnl < 0 else payout
                    roi = pnl / shares if shares > 0 else 0.0
                    key = match_key(ref["resolution_ts"], (average - payout) ** 2, won, roi)
                    if not expected.get(key):
                        continue
                    identity = expected[key].popleft()
                    reported = row.get("realizedPnl") is not None
                    missing_pnl += not reported
                    inserts.append((identity, unit, condition, str(row.get("asset", "")), average,
                                    pnl if reported else None, shares,
                                    average * shares if average > 0 and shares > 0 else None,
                                    "frozen_v1_position"))
                    matched += 1
            remaining = sum(map(len, expected.values()))
            if remaining:
                raise ValueError(f"{arm} economic join leaves {remaining} frozen scoring rows unmatched")
            connection.executemany("INSERT INTO score_economics VALUES (?,?,?,?,?,?,?,?,?)", inserts)
            connection.execute("INSERT INTO completed_wallets VALUES (?,?,?,?,?)",
                               (unit, path.relative_to(root).as_posix(), digest, matched, missing_pnl))
            connection.commit()
            if index % 50 == 0 or index == len(paths):
                logger.info("%s economic companion wallets=%d/%d matched_this_wallet=%d",
                            arm, index, len(paths), matched)
        count = connection.execute("SELECT COUNT(*) FROM score_economics").fetchone()[0]
        missing = connection.execute("SELECT SUM(missing_pnl_rows) FROM completed_wallets").fetchone()[0]
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("economic companion integrity failed")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.close()
    return {"arm": arm, "rows": count, "missing_recorded_pnl_rows": missing or 0,
            "source_store": file_record(store, root), "companion_sha256": sha256_file(output),
            "semantics": "Legacy bought-share denominator retained separately; purchase-cost proxy is average acquisition price times bought shares, not observed bankroll."}


class CachedPolygon(PolygonResolutionClient):
    def __init__(self, cache: Path, *, from_block=0):
        super().__init__(timeout=60, min_delay=.15)
        self.cache = cache
        self.cache.mkdir(parents=True, exist_ok=True)
        self.cache_lock = threading.Lock()
        self.request_gate = RateLimiter(min_delay=.15)
        self.batch_gate = RateLimiter(min_delay=1)
        self.block_hashes = {}
        self.native_clocks = {}
        self.from_block = from_block
        self.event_index = None
        head_path = self.cache / "HEAD.json"
        if head_path.exists():
            self.head = read_json(head_path)["head_block"]
        else:
            response = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})
            self.head = int(response["result"], 16)
            atomic_json(head_path, {"head_block": self.head, "captured_at": utc_now()})
        chain = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
        if int(chain["result"], 16) != 137:
            raise ValueError("common-clock RPC does not report Polygon chain 137")

    def _wait(self):
        self.request_gate.wait()

    def _post(self, payload, rpc_url=None):
        if isinstance(payload, list):
            return [self._post(item, rpc_url) for item in payload]
        if isinstance(payload, dict) and payload.get("method") == "eth_getLogs":
            payload = json.loads(json.dumps(payload))
            if payload["params"][0].get("toBlock") == "latest":
                payload["params"][0]["toBlock"] = hex(self.head)
        key = canonical_hash({"url": rpc_url or self.rpc_url, "payload": payload})
        path = self.cache / f"{key}.json"
        if path.is_file():
            return read_json(path)["response"]
        providers = (rpc_url,) if rpc_url else (self.rpc_url, *self.fallback_rpc_urls)
        errors = []
        for provider in providers:
            try:
                response = super()._post(payload, provider)
                if not isinstance(response, dict) or response.get("result") is None:
                    raise RuntimeError("public RPC lacks an explicit result")
            except RuntimeError as error:
                logger.warning("Common-clock RPC unavailable provider=%s: %s", provider, error)
                errors.append(f"{provider}: {error}")
            else:
                break
        else:
            raise RuntimeError("No complete public RPC response: " + "; ".join(errors))
        with self.cache_lock:
            if not path.exists():
                atomic_json(path, {"request": payload, "rpc_url": provider,
                                   "captured_at": utc_now(), "response": response})
        return read_json(path)["response"]

    def get_block_timestamps(self, block_numbers, batch_size=100):
        numbers = list(dict.fromkeys(int(value) for value in block_numbers))
        missing = []
        for number in numbers:
            request = {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": [hex(number), False]}
            key = canonical_hash({"url": self.rpc_url, "payload": request})
            if not (self.cache / f"{key}.json").exists():
                missing.append(number)
        provider = "https://polygon-bor-rpc.publicnode.com"
        for offset in range(0, len(missing), batch_size):
            batch = missing[offset:offset + batch_size]
            requests = [{"jsonrpc": "2.0", "id": index, "method": "eth_getBlockByNumber",
                         "params": [hex(number), False]} for index, number in enumerate(batch)]
            parent = self.cache / f"batch_{canonical_hash({'url': provider, 'payload': requests})}.json"
            try:
                if parent.exists():
                    response = read_json(parent)["response"]
                else:
                    self.batch_gate.wait()
                    response = super()._post(requests, provider)
                    with self.cache_lock:
                        if not parent.exists():
                            atomic_json(parent, {"request": requests, "rpc_url": provider,
                                                 "captured_at": utc_now(), "response": response})
                if not isinstance(response, list) or len(response) != len(requests):
                    raise ValueError("batch header response count differs")
                by_id = {row["id"]: row for row in response}
                if set(by_id) != set(range(len(requests))):
                    raise ValueError("batch header response identifiers differ")
                parent_hash = sha256_file(parent)
                for index, number in enumerate(batch):
                    body = by_id[index]["result"]
                    if int(body["number"], 16) != number:
                        raise ValueError("batch returned a different block number")
                    if int(body["timestamp"], 16) < 0 or not isinstance(body["hash"], str):
                        raise ValueError("batch returned an invalid timestamp or block hash")
                    request = {**requests[index], "id": 1}
                    path = self.cache / f"{canonical_hash({'url': self.rpc_url, 'payload': request})}.json"
                    projection = {key: body[key] for key in ("number", "timestamp", "hash")}
                    with self.cache_lock:
                        if not path.exists():
                            atomic_json(path, {
                                "request": requests[index], "cache_lookup_request": request,
                                "rpc_url": provider, "parent_batch_file": parent.name,
                                "parent_batch_sha256": parent_hash, "response_is_header_projection": True,
                                "response": {"jsonrpc": "2.0", "id": index, "result": projection},
                            })
            except (RuntimeError, ValueError, KeyError, TypeError) as error:
                logger.error("Batch header source unavailable; using explicit individual RPC reads: %s", error)
        timestamps = {}
        for number in numbers:
            body = self._post({"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                               "params": [hex(number), False]})["result"]
            if int(body["number"], 16) != number:
                raise ValueError("cached header block number differs")
            timestamps[number] = int(body["timestamp"], 16)
            self.block_hashes[number] = body["hash"].lower()
        return timestamps

    def get_resolutions(self, condition_ids):
        records, missing = {}, []
        for event in self.get_resolution_logs(condition_ids):
            if event.get("removed", False):
                continue
            record = decode_condition_resolution_log(event)
            condition, block = record["condition_id"], record["block_number"]
            if condition in records:
                raise ValueError("multiple ConditionResolution logs for one condition")
            if "blockTimestamp" in event:
                timestamp = int(event["blockTimestamp"], 16)
                if timestamp < 0:
                    raise ValueError("native log timestamp is negative")
                clock = timestamp, record["block_hash"]
                if block in self.native_clocks and self.native_clocks[block] != clock:
                    raise ValueError("native events disagree about their block timestamp or hash")
                self.native_clocks[block] = clock
                request = {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                           "params": [hex(block), False]}
                header_path = self.cache / f"{canonical_hash({'url': self.rpc_url, 'payload': request})}.json"
                if header_path.exists():
                    header = read_json(header_path)["response"]["result"]
                    if (int(header["timestamp"], 16), header["hash"].lower()) != clock:
                        raise ValueError("native log timestamp differs from an independently captured header")
                record["block_timestamp"] = timestamp
                record["timestamp_source"] = "native_polygon_rpc_log_blockTimestamp"
            else:
                missing.append(record)
            records[condition] = record
        if missing:
            timestamps = self.get_block_timestamps(row["block_number"] for row in missing)
            for record in missing:
                if self.block_hashes[record["block_number"]] != record["block_hash"]:
                    raise ValueError("event log and timestamp header refer to different block hashes")
                record["block_timestamp"] = timestamps[record["block_number"]]
                record["timestamp_source"] = "separately_captured_polygon_header"
        return records

    def get_resolution_logs(self, condition_ids):
        conditions = list(dict.fromkeys(normalize_bytes32(value) for value in condition_ids))
        if not conditions:
            return []
        if self.event_index is not None:
            with readonly(self.event_index) as index:
                placeholders = ",".join("?" for _ in conditions)
                return [json.loads(row[0]) for row in index.execute(
                    f"SELECT raw_json FROM events WHERE condition_id IN ({placeholders}) ORDER BY block_number,event_key",
                    conditions)]
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{
            "address": CTF_ADDRESS, "fromBlock": hex(self.from_block), "toBlock": hex(self.head),
            "topics": [CONDITION_RESOLUTION_TOPIC, conditions],
        }]}
        try:
            body = self._post(payload)
        except RuntimeError:
            if len(conditions) == 1:
                raise
            logger.warning("Splitting an unavailable log query conditions=%d", len(conditions))
            middle = len(conditions) // 2
            return self.get_resolution_logs(conditions[:middle]) + self.get_resolution_logs(conditions[middle:])
        if not isinstance(body["result"], list):
            raise ValueError("RPC logs result is not an explicit list")
        return body["result"]


def extension_block_window(client):
    path = client.cache / "EXTENSION_WINDOW.json"
    if path.exists():
        result = read_json(path)
        if result["head_block"] != client.head or result["start_ts"] != BASELINE_END + 1:
            raise ValueError("frozen extension block window differs")
        return result

    def timestamp(number):
        return int(client._post({"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                                 "params": [hex(number), False]})["result"]["timestamp"], 16)

    low, high = 0, client.head
    if timestamp(high) < BASELINE_END + 1:
        raise ValueError("frozen chain head precedes extension start")
    while low < high:
        middle = (low + high) // 2
        if timestamp(middle) < BASELINE_END + 1:
            low = middle + 1
        else:
            high = middle
    first, preceding = timestamp(low), timestamp(low - 1) if low else None
    if first < BASELINE_END + 1 or (preceding is not None and preceding >= BASELINE_END + 1):
        raise ValueError("extension block boundary does not bracket the exact start timestamp")
    result = {"from_block": low, "first_block_ts": first, "preceding_block_ts": preceding,
              "head_block": client.head, "start_ts": BASELINE_END + 1,
              "scope": "Only post-baseline resolutions can enter new scores or be admissible after extension BUYs. Missing earlier logs are not an assertion of unresolved status."}
    atomic_json(path, result)
    return result


def build_event_index(client, window):
    path = client.cache / "extension_event_index.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS ranges(first_block INTEGER PRIMARY KEY,last_block INTEGER,source_json TEXT,event_count INTEGER);
        CREATE TABLE IF NOT EXISTS events(event_key TEXT PRIMARY KEY,condition_id TEXT,block_number INTEGER,raw_json TEXT);
        CREATE INDEX IF NOT EXISTS events_condition ON events(condition_id,block_number);
    """)
    identity = canonical_hash(window)
    old = connection.execute("SELECT value FROM metadata WHERE key='window_sha256'").fetchone()
    if old and old[0] != identity:
        raise ValueError("the event-index block window changed")
    if not old:
        connection.execute("INSERT INTO metadata VALUES ('window_sha256',?)", (identity,))
        connection.commit()
    complete = connection.execute("SELECT value FROM metadata WHERE key='complete'").fetchone()
    if complete:
        connection.close()
        return path
    done = {row[0] for row in connection.execute("SELECT first_block FROM ranges")}

    def fetch(first, last):
        request = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{
            "address": CTF_ADDRESS, "fromBlock": hex(first), "toBlock": hex(last),
            "topics": [CONDITION_RESOLUTION_TOPIC],
        }]}
        try:
            body = client._post(request)
            if not isinstance(body["result"], list):
                raise ValueError("range query lacks an explicit log list")
            if len(body["result"]) >= 10000 and first < last:
                raise RuntimeError("split dense range to avoid an ambiguous provider result cap")
        except RuntimeError:
            if first == last:
                raise
            logger.warning("Splitting unavailable or dense event range=%d..%d", first, last)
            middle = (first + last) // 2
            return fetch(first, middle) + fetch(middle + 1, last)
        key = canonical_hash({"url": client.rpc_url, "payload": request})
        source = client.cache / f"{key}.json"
        return [(first, last, source, body["result"])]

    def requests():
        for first in range(window["from_block"], client.head + 1, 20000):
            if first not in done:
                yield first, min(first + 19999, client.head)

    def store_ranges(initial, final, responses):
        require_disk(client.cache)
        inserts, sources = [], []
        for first, last, source, events in responses:
            sources.append({"first_block": first, "last_block": last, "response_file": source.name,
                            "sha256": sha256_file(source), "raw_events": len(events)})
            for event in events:
                if event.get("removed", False):
                    continue
                block = int(event["blockNumber"], 16)
                if (not first <= block <= last or event["address"].lower() != CTF_ADDRESS.lower()
                        or event["topics"][0].lower() != CONDITION_RESOLUTION_TOPIC):
                    raise ValueError("range query broadened beyond its exact contract/topic/block filters")
                condition = normalize_bytes32(event["topics"][1])
                key = canonical_hash([event["blockHash"].lower(), event["transactionHash"].lower(),
                                      int(event["logIndex"], 16)])
                inserts.append((key, condition, block, json.dumps(event, sort_keys=True, separators=(",", ":"))))
        connection.executemany("INSERT OR IGNORE INTO events VALUES (?,?,?,?)", inserts)
        connection.execute("INSERT INTO ranges VALUES (?,?,?,?)",
                           (initial, final, json.dumps(sources), len(inserts)))
        connection.commit()
        logger.info("CTF event census range=%d..%d events=%d through_block=%d/%d",
                    initial, final, len(inserts), final, client.head)

    pending = deque()
    with ThreadPoolExecutor(max_workers=4) as executor:
        for first, last in requests():
            pending.append((first, last, executor.submit(fetch, first, last)))
            if len(pending) < 4:
                continue
            initial, final, future = pending.popleft()
            store_ranges(initial, final, future.result())
        while pending:
            initial, final, future = pending.popleft()
            store_ranges(initial, final, future.result())
    expected = window["from_block"]
    for first, last in connection.execute("SELECT first_block,last_block FROM ranges ORDER BY first_block"):
        if first != expected:
            raise ValueError("event-index ranges contain a gap or overlap")
        expected = last + 1
    if expected != client.head + 1:
        raise ValueError("event-index ranges do not reach the frozen head")
    connection.execute("INSERT INTO metadata VALUES ('complete','1')")
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    return path

def chain_batches(client, conditions):
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = deque()
        for start in range(0, len(conditions), 100):
            batch = conditions[start:start + 100]
            pending.append((start, batch, executor.submit(client.get_resolutions, batch)))
            if len(pending) == 4:
                first, members, future = pending.popleft()
                yield first, members, future.result()
        while pending:
            first, members, future = pending.popleft()
            yield first, members, future.result()


def partition_condition_ids(conditions):
    valid, excluded = [], {}
    for condition in conditions:
        try:
            canonical = normalize_bytes32(condition)
        except ValueError as error:
            canonical, reason = None, str(error)
        else:
            reason = "identifier is not a canonical lower-case bytes32 condition" if canonical != condition else None
        if reason is None:
            valid.append(condition)
        else:
            logger.warning("Condition cannot be queried as a Polygon bytes32 identifier: %s", reason)
            excluded[condition] = {
                "condition_id": condition, "usable_for_simulation": False,
                "resolution_ts": None, "clock_source": None, "outcome_source": None,
                "outcomes": {}, "outcomes_by_index": [],
                "exclusion_reason": "condition_identifier_not_canonical_bytes32",
                "identifier_error": reason,
            }
    return valid, excluded


def build_condition_extension(root: Path, workspace: Path, *, partial: bool = False) -> dict:
    require_disk(workspace)
    directory = workspace / "derived"
    directory.mkdir(exist_ok=True)
    target = directory / "condition_resolution_map_150d.sqlite"
    if not target.exists():
        with readonly(root / "analysis/data/condition_resolution_map_v2.sqlite") as source:
            with sqlite3.connect(target) as copy:
                source.backup(copy)
    capture_bytes = (workspace / "COLLECTION_extension_final.json").read_bytes()
    capture = json.loads(capture_bytes)
    if not partial:
        ready_capture(workspace)
    observations = sqlite3.connect(directory / "condition_observations.sqlite")
    observations.executescript("""
        CREATE TABLE IF NOT EXISTS observations(condition_id TEXT PRIMARY KEY,observed_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS completed_wallets(wallet TEXT PRIMARY KEY,source_sha256 TEXT NOT NULL);
    """)
    for number, row in enumerate(capture["records"], 1):
        path = Path(row["path"])
        digest = sha256_file(path)
        prior = observations.execute("SELECT source_sha256 FROM completed_wallets WHERE wallet=?", (row["wallet"],)).fetchone()
        if prior:
            if prior[0] != digest:
                raise ValueError("condition inventory wallet source changed")
            continue
        inventory = {}
        for item in chain(root_array(path, "trades"), root_array(path, "positions")):
            condition = item["conditionId"]
            observed = inventory.setdefault(condition, {"labels_by_index": {}, "unindexed_labels": []})
            label, index = str(item.get("outcome", "")), item.get("outcomeIndex")
            if index in (0, 1):
                values = observed["labels_by_index"].setdefault(str(index), [])
                if label not in values:
                    values.append(label)
            elif label and label not in observed["unindexed_labels"]:
                observed["unindexed_labels"].append(label)
        for condition, observed in inventory.items():
            prior = observations.execute("SELECT observed_json FROM observations WHERE condition_id=?", (condition,)).fetchone()
            merged = json.loads(prior[0]) if prior else {"labels_by_index": {}, "unindexed_labels": []}
            for index, labels in observed["labels_by_index"].items():
                merged["labels_by_index"][index] = sorted(set(merged["labels_by_index"].get(index, [])) | set(labels))
            merged["unindexed_labels"] = sorted(set(merged["unindexed_labels"]) | set(observed["unindexed_labels"]))
            observations.execute("INSERT OR REPLACE INTO observations VALUES (?,?)", (condition, json.dumps(merged)))
        observations.execute("INSERT INTO completed_wallets VALUES (?,?)", (row["wallet"], digest))
        observations.commit()
        inventory.clear()
        if number % 25 == 0:
            logger.info("Condition inventory wallets=%d/%d", number, len(capture["records"]))
    cache = workspace / "condition_requests"
    cache.mkdir(exist_ok=True)
    client = CachedPolygon(cache / "polygon")
    block_window = extension_block_window(client)
    client.from_block = block_window["from_block"]
    client.event_index = build_event_index(client, block_window)
    connection = open_state_db(target)
    connection.executescript("CREATE TABLE IF NOT EXISTS expansion_checked(condition_id TEXT PRIMARY KEY,observed_sha256 TEXT NOT NULL);")
    done = dict(connection.execute("SELECT condition_id,observed_sha256 FROM expansion_checked"))
    todo = []
    for condition, observed_json in observations.execute("SELECT condition_id,observed_json FROM observations ORDER BY condition_id"):
        old = connection.execute("SELECT usable,resolution_ts FROM condition_records WHERE condition_id=?", (condition,)).fetchone()
        changed_observations = condition in done and done[condition] != canonical_hash(json.loads(observed_json))
        if changed_observations or (condition not in done and (old is None or old[0] != 1)):
            todo.append(condition)
    todo, invalid_records = partition_condition_ids(todo)
    if invalid_records:
        store_condition_records(connection, invalid_records)
        connection.executemany("INSERT OR REPLACE INTO expansion_checked VALUES (?,?)", [
            (condition, canonical_hash(json.loads(observations.execute(
                "SELECT observed_json FROM observations WHERE condition_id=?", (condition,)).fetchone()[0])))
            for condition in invalid_records
        ])
        connection.commit()
    for start, batch, chains in chain_batches(client, todo):
        markets = []
        relevant = [condition for condition in batch if condition in chains]
        for offset in range(0, len(relevant), 100):
            part = relevant[offset:offset + 100]
            gamma_path = cache / f"gamma_{canonical_hash(part)}.json"
            if gamma_path.exists():
                markets.extend(read_json(gamma_path)["markets"])
            else:
                response = gamma.get_markets_by_condition_ids(part, closed=True)
                atomic_json(gamma_path, {"conditions": part, "captured_at": utc_now(), "markets": response})
                markets.extend(response)
        markets = {str(row["conditionId"]).lower(): row for row in markets if row.get("conditionId")}
        records = {}
        observed_batch = {
            condition: json.loads(observations.execute(
                "SELECT observed_json FROM observations WHERE condition_id=?", (condition,)).fetchone()[0])
            for condition in batch
        }
        for condition in batch:
            record = build_condition_record(condition, markets.get(condition), chains.get(condition), observed_batch[condition])
            if condition in chains:
                record["chain_timestamp_source"] = chains[condition]["timestamp_source"]
            if record["clock_source"] != "polygon_condition_resolution":
                record["usable_for_simulation"] = False
                record["exclusion_reason"] = "new_extension_requires_polygon_condition_resolution"
            records[condition] = record
        store_condition_records(connection, records)
        connection.executemany("INSERT OR REPLACE INTO expansion_checked VALUES (?,?)",
                               ((condition, canonical_hash(observed_batch[condition])) for condition in batch))
        connection.commit()
        logger.info("Extension common-clock mapping checked=%d/%d", min(start + 100, len(todo)), len(todo))
    accounting = Counter()
    for (condition,) in observations.execute("SELECT condition_id FROM observations"):
        row = connection.execute("SELECT usable,exclusion_reason FROM condition_records WHERE condition_id=?", (condition,)).fetchone()
        accounting["usable" if row and row[0] else (row[1] if row else "missing")] += 1
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    checked_total = connection.execute("SELECT COUNT(*) FROM expansion_checked").fetchone()[0]
    connection.close()
    condition_count = observations.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    observations.close()
    return {"encountered_conditions": condition_count, "new_or_previously_unusable_checked": len(todo),
            "checked_condition_count_total": checked_total,
            "partial_collection": partial, "wallets_available": len(capture["records"]),
            "collection_manifest_sha256": hashlib.sha256(capture_bytes).hexdigest(),
            "frozen_chain_head_block": client.head,
            "resolution_query_window": block_window,
            "event_index_sha256": sha256_file(client.event_index),
            "accounting": dict(accounting), "condition_store_sha256": sha256_file(target)}


def append_extension(root: Path, workspace: Path) -> dict:
    capture_path = workspace / "COLLECTION_extension_final.json"
    capture = read_json(capture_path)
    ready_capture(workspace)
    audit = read_json(workspace / "BUILD_CONDITIONS.json")["results"]
    if (audit["partial_collection"] or audit["wallets_available"] != capture["completed_wallets"]
            or audit["collection_manifest_sha256"] != sha256_file(capture_path)
            or audit["condition_store_sha256"] != sha256_file(workspace / "derived/condition_resolution_map_150d.sqlite")):
        raise ValueError("append requires a finalized condition map bound to this collection")
    target = workspace / "derived/oos_event_store_150d_v1.sqlite"
    base = root / "analysis/data/oos_event_store_60d_v1.sqlite"
    if not target.exists():
        with readonly(base) as source, sqlite3.connect(target) as copy:
            source.backup(copy)
    econ_target = workspace / "derived/prospective_150d_economics.sqlite"
    if not econ_target.exists():
        source = sqlite3.connect(workspace / "derived/prospective_economics.sqlite")
        with sqlite3.connect(econ_target) as copy:
            source.backup(copy)
        source.close()
    economics = economics_db(econ_target)
    economics.close()
    connection = sqlite3.connect(target)
    connection.execute("ATTACH DATABASE ? AS economics", (str(econ_target),))
    connection.executescript("""
        PRAGMA journal_mode=DELETE;
        PRAGMA economics.journal_mode=DELETE;
        CREATE TABLE IF NOT EXISTS extension_wallets(wallet_id INTEGER PRIMARY KEY,
            source_sha256 TEXT NOT NULL, trade_rows INTEGER, score_rows INTEGER,
            ambiguous_position_rows INTEGER, excluded_scores_json TEXT);
    """)
    done = {row[0]: row[1] for row in connection.execute("SELECT wallet_id,source_sha256 FROM extension_wallets")}
    wallets = dict(connection.execute("SELECT wallet,wallet_id FROM source_wallets"))
    captured_wallets = {row["wallet"] for row in capture["records"]}
    excluded = set(read_json(workspace / "ENTITY_EXCLUSIONS.json")["excluded_wallets"])
    if captured_wallets != set(wallets) - excluded or len(captured_wallets) != len(capture["records"]):
        raise ValueError("captured extension does not match the unique locked-wallet universe")
    with readonly(workspace / "derived/condition_resolution_map_150d.sqlite") as conditions:
        for number, item in enumerate(capture["records"], 1):
            wallet = item["wallet"]
            unit = wallets[wallet]
            path = Path(item["path"])
            digest = sha256_file(path)
            if unit in done:
                if done[unit] != digest:
                    raise ValueError("captured extension wallet changed since checkpoint")
                continue
            refs = load_condition_records(conditions, {
                row["conditionId"] for row in chain(root_array(path, "trades"), root_array(path, "positions"))
            })
            trades, trade_count = [], 0
            for row in root_array(path, "trades"):
                if row["side"] != "BUY" or not BASELINE_END < row["timestamp"] <= END_150:
                    raise ValueError("extension trade is outside the fixed BUY/time window")
                status, resolved, outcome, source = resolution_status(refs.get(row["conditionId"]), row["outcome"], row["outcomeIndex"])
                trades.append((unit, row["timestamp"], row["asset"], row["conditionId"], row["outcome"],
                               row["side"], row["price"], row["size"], status, resolved, outcome, source))
                if len(trades) == 20000:
                    connection.executemany("""INSERT INTO trade_events(wallet_id,ts,asset,condition_id,outcome_side,side,
                        leader_price,leader_size,resolution_status,resolution_ts,outcome,clock_source)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", trades)
                    trade_count += len(trades)
                    trades.clear()
            connection.executemany("""INSERT INTO trade_events(wallet_id,ts,asset,condition_id,outcome_side,side,
                leader_price,leader_size,resolution_status,resolution_ts,outcome,clock_source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", trades)
            trade_count += len(trades)
            scores = ambiguous = 0
            excluded = Counter()
            for row in root_array(path, "positions"):
                ref = refs.get(row["conditionId"])
                if row.get("position_identity_ambiguous"):
                    ambiguous += 1
                    excluded["ambiguous_lifecycle_economics"] += 1
                    continue
                status, resolved, payout, source = resolution_status(ref, row["outcome"], row["outcomeIndex"])
                if status != 3:
                    excluded[f"condition_status_{status}"] += 1
                    continue
                if source != "polygon_condition_resolution":
                    excluded["non_polygon_new_score_clock"] += 1
                    continue
                if not BASELINE_END < resolved <= END_150:
                    excluded["outside_new_score_window"] += 1
                    continue
                average, pnl, shares = row["avgPrice"], row["totalPnl"], row["totalBought"]
                if not 0 <= average <= 1:
                    excluded["invalid_average_acquisition_price"] += 1
                    continue
                if shares <= 0:
                    excluded["nonpositive_lifetime_bought_shares"] += 1
                    continue
                won = 1.0 if pnl > 0 else 0.0 if pnl < 0 else payout
                cursor = connection.execute(
                    "INSERT INTO resolution_events(wallet_id,resolution_ts,brier,won,return_per_dollar) VALUES (?,?,?,?,?)",
                    (unit, resolved, (average - payout) ** 2, won, pnl / shares if shares > 0 else 0.0),
                )
                connection.execute("INSERT INTO economics.score_economics VALUES (?,?,?,?,?,?,?,?,?)", (
                    cursor.lastrowid, unit, row["conditionId"], row["asset"], average, pnl, shares,
                    row["purchase_cost_proxy_usdc"], "v2_terminal_position",
                ))
                scores += 1
            connection.execute("INSERT INTO extension_wallets VALUES (?,?,?,?,?,?)",
                               (unit, digest, trade_count, scores, ambiguous, json.dumps(dict(excluded))))
            connection.execute("UPDATE source_wallets SET n_trades=n_trades+? WHERE wallet_id=?", (trade_count, unit))
            connection.commit()
            if number % 50 == 0 or number == len(capture["records"]):
                logger.info("Extended event store wallets=%d/%d", number, len(capture["records"]))
    connection.execute("UPDATE metadata SET value=? WHERE key='end_ts'", (str(END_150),))
    connection.commit()
    result = {
        "trade_rows": connection.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0],
        "new_trade_rows": connection.execute("SELECT SUM(trade_rows) FROM extension_wallets").fetchone()[0],
        "new_scoring_rows": connection.execute("SELECT SUM(score_rows) FROM extension_wallets").fetchone()[0],
        "new_ambiguous_positions_excluded": connection.execute("SELECT SUM(ambiguous_position_rows) FROM extension_wallets").fetchone()[0],
        "extension_wallet_count": connection.execute("SELECT COUNT(*) FROM extension_wallets").fetchone()[0],
        "retained_complete_wallet_count": connection.execute("SELECT COUNT(*) FROM source_wallets WHERE complete=1").fetchone()[0],
    }
    logger.info("Checking integrity of the new extended event store")
    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("extended store integrity failed")
    connection.close()
    result["store_sha256"] = sha256_file(target)
    result["economics_sha256"] = sha256_file(econ_target)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--stage", choices=("economics", "conditions", "conditions-partial", "log-index", "append"), required=True)
    args = parser.parse_args()
    setup_logging(args.workspace / f"build_{args.stage}.log")
    (args.workspace / "derived").mkdir(exist_ok=True)
    if args.stage == "economics":
        result = {arm: build_economics(args.root, arm, args.workspace / f"derived/{arm}_economics.sqlite")
                  for arm in ("historical", "prospective")}
    elif args.stage == "log-index":
        client = CachedPolygon(args.workspace / "condition_requests/polygon")
        window = extension_block_window(client)
        path = build_event_index(client, window)
        result = {"event_index_sha256": sha256_file(path), "window": window}
    elif args.stage in ("conditions", "conditions-partial"):
        result = build_condition_extension(args.root, args.workspace, partial=args.stage.endswith("-partial"))
    else:
        result = append_extension(args.root, args.workspace)
    atomic_json(args.workspace / f"BUILD_{args.stage.upper()}.json",
                {"finished_at": utc_now(), "producer_sha256": sha256_file(Path(__file__)), "results": result})


if __name__ == "__main__":
    main()
