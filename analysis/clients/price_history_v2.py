"""New-cache-only quote access with immutable legacy reads and exact-token v2 fallback."""
from __future__ import annotations

import gzip
import calendar
import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

import requests
import ijson

from .data_api_v2 import DataAPIv2, integer, normalize_trade, number
from analysis.studies.d1_rebuild.price_history_client import PriceHistoryClient, _cache_exists, _dump_cache, _load_cache
from analysis.studies.d1_rebuild.methods_expansion_common import require_disk

logger = logging.getLogger(__name__)


class ExpansionPriceClient(PriceHistoryClient):
    def __init__(self, new_cache: Path, frozen_roots: list[Path], *, live: bool = True):
        super().__init__(cache_dir=str(new_cache / "price_history"),
                         trades_cache_dir=str(new_cache / "market_trades"),
                         rate_limit_seconds=.12, timeout=30, max_retries=2)
        self.offline = not live
        self.new_cache = new_cache
        self.producer_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.dependencies = {
            cls.__module__: hashlib.sha256(Path(sys.modules[cls.__module__].__file__).read_bytes()).hexdigest()
            for cls in (DataAPIv2, PriceHistoryClient)
        }
        self.dependency_fingerprint = hashlib.sha256(json.dumps({
            "adapter": self.producer_sha256, "dependencies": self.dependencies,
        }, sort_keys=True).encode()).hexdigest()
        self.frozen_roots = frozen_roots
        self.v2 = DataAPIv2()
        self.used_files = {}
        self.active_sources = set()
        self.prefetched_windows = set()
        self.thread_sessions = threading.local()
        self.prefetch_errors = []
        self.worker_sessions = []
        self.executor = ThreadPoolExecutor(max_workers=32)
        self.query_path = new_cache / f"quote_lookup_{self.dependency_fingerprint[:16]}.sqlite"
        self.query_db = sqlite3.connect(self.query_path)
        self.query_db.execute("""
            CREATE TABLE IF NOT EXISTS quotes(asset TEXT,condition_id TEXT,target INTEGER,secondary INTEGER,
                status TEXT,payload TEXT,PRIMARY KEY(asset,condition_id,target,secondary))
        """)
        self.query_db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT)")
        self.query_db.execute("""
            CREATE TABLE IF NOT EXISTS condition_feeds(
                id INTEGER PRIMARY KEY,condition_id TEXT UNIQUE,sha256 TEXT,retention_floor_ts INTEGER)
        """)
        self.query_db.execute("""
            CREATE TABLE IF NOT EXISTS condition_trades(
                feed_id INTEGER,asset TEXT,timestamp INTEGER,transaction_hash TEXT,price REAL)
        """)
        self.query_db.execute("""
            CREATE INDEX IF NOT EXISTS condition_trade_time ON condition_trades(feed_id,asset,timestamp)
        """)
        recorded = self.query_db.execute("SELECT value FROM metadata WHERE key='producer_sha256'").fetchone()
        if recorded and recorded[0] != self.producer_sha256:
            raise ValueError("quote lookup producer changed; preserve the old cache and use a new version")
        if not recorded:
            self.query_db.execute("INSERT INTO metadata VALUES ('producer_sha256',?)", (self.producer_sha256,))
        self.query_db.commit()
        self.lookup_calls = 0

    def _record(self, path: Path, role: str):
        value = f"{role}/{path.name}"
        self.active_sources.add(value)
        if value in self.used_files:
            return
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        self.used_files[value] = {"root_role": role, "filename": path.name,
                                  "sha256": digest.hexdigest(), "bytes": path.stat().st_size}

    def _http_session(self):
        if threading.current_thread() is threading.main_thread():
            return self._session
        if not hasattr(self.thread_sessions, "session"):
            self.thread_sessions.session = requests.Session()
            self.worker_sessions.append(self.thread_sessions.session)
        return self.thread_sessions.session

    def _fetch_window(self, asset, start_ts, end_ts):
        name = Path(self._cache_path(asset, start_ts, end_ts)).name
        for index, root in enumerate(self.frozen_roots):
            path = root / "analysis/data/price_history" / name
            if _cache_exists(str(path)):
                actual = Path(str(path) + ".gz") if Path(str(path) + ".gz").is_file() else path
                self._record(actual, f"legacy_root_{index}")
                return _load_cache(str(path))
        path = Path(self._cache_path(asset, start_ts, end_ts))
        if _cache_exists(str(path)):
            payload = _load_cache(str(path))
        else:
            if self.offline:
                raise FileNotFoundError(f"offline expansion quote cache miss: {path.name}")
            payload = None
            for attempt in range(self.max_retries + 1):
                self._wait_rate_limit()
                response = self._http_session().get("https://clob.polymarket.com/prices-history", params={
                    "market": asset, "startTs": start_ts, "endTs": end_ts, "fidelity": self.fidelity,
                }, timeout=(15, self.timeout))
                if response.status_code in (408, 425, 429) or response.status_code >= 500:
                    if attempt < self.max_retries:
                        logger.warning("CLOB quote retry HTTP=%d attempt=%d", response.status_code, attempt + 1)
                        time.sleep(2 ** attempt)
                        continue
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict) or not isinstance(body.get("history"), list):
                    raise ValueError("CLOB response lacks an explicit history list")
                payload = body["history"]
                break
            if payload is None:
                raise RuntimeError("CLOB query did not yield a verified history response")
            _dump_cache(str(path), payload)
        actual = Path(str(path) + ".gz")
        if actual.is_file():
            self._record(actual, "new_clob")
        else:
            raise RuntimeError("CLOB query failed without a stable cached response")
        return payload

    def prefetch_candidates(self, candidates, delay: int):
        pending = set()
        for row in candidates:
            target = row["action_ts"] + delay
            if row["resolution_status"] != 3 or row["resolution_ts"] is None or target >= row["resolution_ts"]:
                continue
            for start, end in self._history_windows(target, target + 7 * 86400):
                key = row["asset"], start, end
                if key not in self.prefetched_windows:
                    pending.add(key)
        if not pending:
            return
        logger.info("Prefetch exact quote windows=%d workers=32 delay=%d", len(pending), delay)
        iterator = iter(sorted(pending))
        completed = 0
        while batch := list(islice(iterator, 500)):
            require_disk(self.new_cache)
            futures = [(key, self.executor.submit(self._fetch_window, *key)) for key in batch]
            for key, future in futures:
                try:
                    future.result()
                except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
                    logger.error("Quote prefetch unavailable key_suffix=%s: %s", key[0][-8:], error)
                    self.prefetch_errors.append({"key_sha256": hashlib.sha256(
                        json.dumps(key).encode()).hexdigest(), "error": f"{type(error).__name__}: {error}"})
                else:
                    self.prefetched_windows.add(key)
                completed += 1
            logger.info("Quote prefetch windows=%d/%d failures=%d",
                        completed, len(pending), len(self.prefetch_errors))

    def _fetch_trades_for_market(self, market_id):
        name = Path(self._trades_cache_path(market_id)).name
        for index, root in enumerate(self.frozen_roots):
            path = root / "analysis/data/market_trades" / name
            if _cache_exists(str(path)):
                actual = Path(str(path) + ".gz") if Path(str(path) + ".gz").is_file() else path
                self._record(actual, f"legacy_trade_root_{index}")
                return _load_cache(str(path))
        raise FileNotFoundError("new market-trade lookup requires a complete v2 condition feed")

    def _condition_price_at(self, condition_id, asset, target_ts, end_ts):
        key = hashlib.sha256(condition_id.encode()).hexdigest()
        path = self.new_cache / "market_trades" / f"v2_full_condition_{key}.json.gz"
        if not path.exists():
            if self.offline:
                raise FileNotFoundError("offline complete condition-trade response is absent")
            require_disk(self.new_cache)
            captured = datetime.now(timezone.utc)
            year = captured.year - 3
            floor = captured.replace(year=year, day=min(captured.day, calendar.monthrange(year, captured.month)[1]))
            if target_ts < floor.timestamp():
                raise FileNotFoundError("unarchived condition-trade target predates the documented three-year feed")
            filters = {"condition": condition_id, "limit": 500, "taker_only": "true"}
            temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
            pages, count = [], 0
            try:
                with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                    handle.write('{"trades":[')
                    for batch, metadata in self.v2.pages("trades", filters):
                        pages.append(metadata)
                        for item in batch:
                            row = normalize_trade(item)
                            if row["conditionId"] != condition_id.lower():
                                raise ValueError("complete condition-trade feed broadened beyond its condition")
                            if count:
                                handle.write(",\n")
                            json.dump(row, handle, allow_nan=False, separators=(",", ":"))
                            count += 1
                        if len(pages) % 20 == 0:
                            require_disk(self.new_cache)
                            logger.info("Condition quote feed suffix=%s pages=%d rows=%d",
                                        condition_id[-8:], len(pages), count)
                    handle.write('],"collection":')
                    json.dump({
                        "filters": filters, "pages": pages, "complete": True,
                        "capture_started_at": captured.isoformat(), "retention_floor_ts": int(floor.timestamp()),
                        "time_filtering": "Condition shape ignores server time bounds; full returned feed filtered client-side.",
                    }, handle, allow_nan=False)
                    handle.write("}\n")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        self._record(path, "new_v2_complete_condition_trades")
        digest = self.used_files[f"new_v2_complete_condition_trades/{path.name}"]["sha256"]
        feed = self.query_db.execute(
            "SELECT id,sha256,retention_floor_ts FROM condition_feeds WHERE condition_id=?", (condition_id,),
        ).fetchone()
        if feed is None:
            with gzip.open(path, "rb") as handle:
                collection = next(ijson.items(handle, "collection", use_float=True), None)
            if (not collection or collection.get("complete") is not True
                    or collection["filters"]["condition"].lower() != condition_id.lower()):
                raise ValueError("cached condition feed does not establish a complete condition query")
            floor = integer(collection["retention_floor_ts"], "condition feed retention floor")
            feed_id = self.query_db.execute("SELECT COALESCE(MAX(id),0)+1 FROM condition_feeds").fetchone()[0]
            self.query_db.execute("SAVEPOINT condition_feed_index")
            try:
                with gzip.open(path, "rb") as handle:
                    pending, count = [], 0
                    for row in ijson.items(handle, "trades.item", use_float=True):
                        if row["conditionId"] != condition_id.lower():
                            raise ValueError("cached condition feed contains a different condition")
                        pending.append((feed_id, str(row["asset"]), row["timestamp"],
                                        row["transactionHash"], row["price"]))
                        count += 1
                        if len(pending) == 1000:
                            self.query_db.executemany("INSERT INTO condition_trades VALUES (?,?,?,?,?)", pending)
                            pending.clear()
                        if count % 100000 == 0:
                            require_disk(self.new_cache)
                            logger.info("Indexing condition quote feed suffix=%s rows=%d", condition_id[-8:], count)
                    self.query_db.executemany("INSERT INTO condition_trades VALUES (?,?,?,?,?)", pending)
                self.query_db.execute("INSERT INTO condition_feeds VALUES (?,?,?,?)",
                                      (feed_id, condition_id, digest, floor))
            except (OSError, ValueError, sqlite3.Error):
                self.query_db.execute("ROLLBACK TO condition_feed_index")
                self.query_db.execute("RELEASE condition_feed_index")
                raise
            self.query_db.execute("RELEASE condition_feed_index")
            self.query_db.commit()
            feed = feed_id, digest, floor
        if feed[1] != digest:
            raise ValueError("indexed condition feed differs from its immutable captured response")
        if target_ts < feed[2]:
            raise FileNotFoundError("cached condition feed does not establish coverage before its retention floor")
        row = self.query_db.execute("""
            SELECT timestamp,price FROM condition_trades
            WHERE feed_id=? AND asset=? AND timestamp BETWEEN ? AND ?
            ORDER BY timestamp,transaction_hash LIMIT 1
        """, (feed[0], str(asset), target_ts, end_ts)).fetchone()
        return {"t": row[0], "p": row[1], "source": "trades"} if row is not None else None

    def get_price_at(self, asset, target_ts, search_window_seconds=7 * 86400, condition_id=None,
                     allow_secondary=False):
        if condition_id is None:
            raise ValueError("the v2 exact-token fallback requires a condition ID")
        cached = self.query_db.execute(
            "SELECT status,payload FROM quotes WHERE asset=? AND condition_id=? AND target=? AND secondary=?",
            (asset, condition_id, int(target_ts), int(allow_secondary)),
        ).fetchone()
        if cached:
            payload = json.loads(cached[1])
            self.used_files.update(payload["sources"])
            if cached[0] == "available":
                return payload["observation"]
            if cached[0] == "empty":
                return None
            raise RuntimeError("previous quote query is unavailable, not an empty observation")
        self.active_sources = set()
        points = self.get_history(asset, target_ts, target_ts + search_window_seconds)
        result = next(({"t": row["t"], "p": row["p"], "source": "history"}
                       for row in points if row["t"] >= target_ts), None)
        if result is None:
            try:
                # Read frozen exact-asset trades first; no v1 endpoint is called.
                archived_feed = False
                for market in (condition_id, asset):
                    try:
                        rows = self._fetch_trades_for_market(market)
                    except FileNotFoundError:
                        continue
                    archived_feed = True
                    usable = [row for row in rows if str(row.get("asset")) == str(asset)
                              and target_ts <= row["t"] <= target_ts + search_window_seconds]
                    if usable:
                        row = min(usable, key=lambda row: row["t"])
                        result = {"t": row["t"], "p": row["p"], "source": "trades"}
                        break
                if result is None and not archived_feed:
                    result = self._condition_price_at(condition_id, asset, target_ts,
                                                      target_ts + search_window_seconds)
                if result is None and allow_secondary:
                    query_key = hashlib.sha256(json.dumps(
                        [asset, target_ts, target_ts + search_window_seconds]).encode()).hexdigest()
                    path = self.new_cache / "price_history" / f"data_v2_intervals_{query_key}.json.gz"
                    if path.exists():
                        with gzip.open(path, "rt", encoding="utf-8") as handle:
                            payload = json.load(handle)
                    else:
                        if self.offline:
                            raise FileNotFoundError("offline secondary v2 history is absent")
                        filters = {
                            "token_id": asset, "start": target_ts,
                            "end": target_ts + search_window_seconds, "limit": 500,
                        }
                        history, pages = [], []
                        for batch, metadata in self.v2.pages("prices-history", filters):
                            pages.append(metadata)
                            for item in batch:
                                timestamp = integer(item.get("timestamp", item.get("t")), "price timestamp")
                                price = number(item.get("price", item.get("p")), "historical price")
                                if not target_ts <= timestamp <= target_ts + search_window_seconds or not 0 <= price <= 1:
                                    raise ValueError("secondary v2 history violated its query window or price bounds")
                                resolution = integer(item["resolution_seconds"], "history resolution_seconds")
                                history.append({"t": timestamp, "p": price, "resolution_seconds": resolution})
                        history.sort(key=lambda item: item["t"] + item["resolution_seconds"])
                        payload = {"history": history, "metadata": {"filters": filters, "pages": pages}}
                        with gzip.open(path, "wt", encoding="utf-8") as handle:
                            json.dump(payload, handle)
                    self._record(path, "secondary_v2_history")
                    usable = [row for row in payload["history"]
                              if (row["resolution_seconds"] != 0 or row["p"] not in (0.0, 1.0))
                              and row["t"] + row["resolution_seconds"] <= target_ts + search_window_seconds]
                    if usable:
                        row = usable[0]
                        result = {"t": row["t"] + row["resolution_seconds"], "p": row["p"],
                                  "source": "v2_history", "observation_interval_start": row["t"],
                                  "resolution_seconds": row["resolution_seconds"],
                                  "possible_synthetic_settlement_points_excluded": sum(
                                      point["resolution_seconds"] == 0 and point["p"] in (0.0, 1.0)
                                      for point in payload["history"])}
            except (RuntimeError, ValueError, OSError) as error:
                logger.error("Exact-token quote unavailable target=%d: %s", target_ts, error)
                raise
        self.query_db.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?)", (
            asset, condition_id, int(target_ts), int(allow_secondary),
            "available" if result is not None else "empty",
            json.dumps({"observation": result,
                        "sources": {key: self.used_files[key] for key in sorted(self.active_sources)}}),
        ))
        self.lookup_calls += 1
        if self.lookup_calls % 200 == 0:
            self.query_db.commit()
            logger.info("Quote lookup checkpoints=%d files=%d", self.lookup_calls, len(self.used_files))
        return result

    def close(self):
        self.executor.shutdown(wait=True)
        for session in self.worker_sessions:
            session.close()
        self.v2.session.close()
        self._session.close()
        manifest_path = self.new_cache / "QUOTE_RESPONSE_INPUTS.json"
        manifest_path.write_text(json.dumps({
            "producer_sha256": self.producer_sha256, "inputs": list(self.used_files.values()),
            "dependency_sha256": self.dependencies,
            "dependency_fingerprint": self.dependency_fingerprint,
            "prefetch_errors": self.prefetch_errors,
        }, indent=2) + "\n", encoding="utf-8")
        self.query_db.commit()
        self.query_db.close()
