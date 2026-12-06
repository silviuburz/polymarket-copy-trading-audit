"""
Polymarket prices-history endpoint client with on-disk caching.

The endpoint:
    GET https://clob.polymarket.com/prices-history
    params: market (asset_id), startTs, endTs, fidelity (minutes)

Constraints discovered during investigation (May 7, 2026):
- Maximum window: ~7 days. Larger windows return HTTP 400.
- ~150 hourly points returned per query at fidelity=60 (60 minutes) over a 7-day window.
- Interval-based queries (interval=1d) return empty for resolved markets;
  use explicit startTs/endTs.

Caching: each unique (asset, start_day, end_day) tuple is cached as a
single JSON file under data/price_history/. Files are immutable once
written — re-runs read from cache.

Usage:
    from price_history_client import PriceHistoryClient
    client = PriceHistoryClient()
    points = client.get_history(asset_id, start_ts, end_ts)
    price = client.get_price_at(asset_id, target_ts)  # next approximate observation
"""

import bisect
import gzip
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Optional

import requests


CLOB_BASE = "https://clob.polymarket.com"
DATA_API_BASE = "https://data-api.polymarket.com"
DEFAULT_CACHE_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "price_history"
)
DEFAULT_TRADES_CACHE_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "market_trades"
)

# 7-day max window discovered empirically; use 6 days to leave margin
MAX_WINDOW_SECONDS = 6 * 86400

# data-api /trades pagination guard; verified May 8, 2026 that the API
# starts returning HTTP 400 around offset=3500 for active markets, but
# typical follower pricing only needs trades within a small time window
# around T+Δ, so a few hundred is plenty.
TRADES_MAX_OFFSET = 5000
TRADES_PAGE_SIZE = 500

logger = logging.getLogger(__name__)


# ── transparent gzip cache helpers ───────────────────────────────────────
# Cache paths are constructed as `<stem>.json`. On read we prefer the
# gzipped sibling `<stem>.json.gz` if present, falling back to the legacy
# uncompressed `.json`. On write we always emit `.json.gz` and remove any
# stale uncompressed sibling. This keeps the API of the helpers identical
# to the original `open(path,'r/w')+json.load/dump` pattern.

def _cache_exists(path: str) -> bool:
    return os.path.exists(path + ".gz") or os.path.exists(path)

def _load_cache(path: str):
    gz = path + ".gz"
    if os.path.exists(gz):
        with gzip.open(gz, "rt", encoding="utf-8") as f:
            return json.load(f)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def _dump_cache(path: str, obj) -> None:
    gz = path + ".gz"
    # Per-process + per-thread temp suffix so concurrent writers in
    # different processes don't collide on the same .tmp filename
    # (causes WinError 32 on os.replace on Windows).
    tmp = f"{gz}.tmp.{os.getpid()}.{threading.get_ident()}"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, gz)
    # Remove stale uncompressed sibling so we don't double-count disk.
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


class PriceHistoryClient:
    """Cached client for the Polymarket prices-history endpoint.

    Args:
        cache_dir: Directory for on-disk cache. Defaults to
            analysis/data/price_history/.
        rate_limit_seconds: Minimum delay between live API requests.
        fidelity: Minutes between observations requested (60 = 60-minute
            hourly resolution).
        timeout: HTTP request timeout in seconds.
    """

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        rate_limit_seconds: float = 0.1,
        fidelity: int = 60,
        timeout: int = 20,
        max_retries: int = 3,
        trades_cache_dir: Optional[str] = None,
        pool_size: int = 32,
    ):
        self.cache_dir = cache_dir or DEFAULT_CACHE_DIR
        os.makedirs(self.cache_dir, exist_ok=True)
        self.trades_cache_dir = trades_cache_dir or DEFAULT_TRADES_CACHE_DIR
        os.makedirs(self.trades_cache_dir, exist_ok=True)
        self.rate_limit_seconds = rate_limit_seconds
        self.fidelity = fidelity
        self.timeout = timeout
        self.max_retries = max_retries
        self.offline = os.environ.get("POLYMARKET_OFFLINE", "").lower() in {
            "1",
            "true",
            "yes",
        }
        self._last_request_ts = 0.0

        # Connection-pooled session: reusing a single TCP+TLS connection
        # turns a cold cache miss from ~500ms (handshake) to ~50ms (just
        # request/response). Critical for sweeps over uncached markets.
        self._session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=pool_size,
            pool_maxsize=pool_size,
        )
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

        # Thread-safe gate around the rate-limit window. Multiple threads in
        # the prefetch pass race on `_last_request_ts` without this.
        self._rate_lock = threading.Lock()

        # Stats
        self.cache_hits = 0
        self.cache_misses = 0
        self.api_errors = 0
        # Fallback stats — track how often we had to fall back to /trades
        self.trades_fallback_used = 0
        self.trades_fallback_succeeded = 0
        self.trades_cache_hits = 0
        self.trades_cache_misses = 0

    def _cache_path(self, asset: str, start_ts: int, end_ts: int) -> str:
        """Build a cache file path for this query.

        Callers pass day-aligned windows, so the exact bounds are both stable
        across intraday targets and identical to the fetched content.
        """
        asset_short = hashlib.sha256(asset.encode()).hexdigest()[:16]
        return os.path.join(
            self.cache_dir,
            f"{asset_short}_v2_{int(start_ts)}_{int(end_ts)}.json",
        )

    def _history_windows(self, start_ts: int, end_ts: int) -> list[tuple[int, int]]:
        if end_ts <= start_ts:
            return []
        day = 86400
        aligned_start = (int(start_ts) // day) * day
        aligned_end = ((int(end_ts) + day - 1) // day) * day
        windows = []
        cursor = aligned_start
        while cursor < aligned_end:
            window_end = min(cursor + MAX_WINDOW_SECONDS, aligned_end)
            windows.append((cursor, window_end))
            cursor = window_end
        return windows

    def _wait_rate_limit(self):
        with self._rate_lock:
            elapsed = time.monotonic() - self._last_request_ts
            if elapsed < self.rate_limit_seconds:
                time.sleep(self.rate_limit_seconds - elapsed)
            self._last_request_ts = time.monotonic()

    def _fetch_window(self, asset: str, start_ts: int, end_ts: int) -> list[dict]:
        """Fetch a single window from the API. Caller ensures window <= 7 days."""
        cache_path = self._cache_path(asset, start_ts, end_ts)

        if _cache_exists(cache_path):
            self.cache_hits += 1
            return _load_cache(cache_path)

        self.cache_misses += 1
        if self.offline:
            raise FileNotFoundError(
                f"offline price-history cache miss: {cache_path}"
            )

        params = {
            "market": asset,
            "startTs": int(start_ts),
            "endTs": int(end_ts),
            "fidelity": self.fidelity,
        }

        for attempt in range(self.max_retries):
            self._wait_rate_limit()
            try:
                resp = self._session.get(
                    f"{CLOB_BASE}/prices-history", params=params, timeout=self.timeout
                )
                if resp.status_code == 200:
                    data = resp.json()
                    history = data.get("history", []) if isinstance(data, dict) else []
                    # Always cache, even empty results — empty means "no data
                    # available for this market in this window," which is
                    # itself a stable answer worth caching.
                    _dump_cache(cache_path, history)
                    return history
                if resp.status_code == 429:
                    delay = 2 ** (attempt + 1)
                    logger.warning(
                        "Rate limited (429) for %s; backing off %ds (attempt %d)",
                        asset[:16], delay, attempt + 1,
                    )
                    time.sleep(delay)
                    continue
                if resp.status_code == 400:
                    # Window too long (or some other client error). Don't
                    # retry; cache an empty result so we don't keep hitting it.
                    logger.warning(
                        "HTTP 400 for %s window %d-%d: %s",
                        asset[:16], start_ts, end_ts, resp.text[:120],
                    )
                    _dump_cache(cache_path, [])
                    return []
                if resp.status_code >= 500:
                    delay = 2 ** (attempt + 1)
                    logger.warning(
                        "HTTP %d for %s; retrying in %ds",
                        resp.status_code, asset[:16], delay,
                    )
                    time.sleep(delay)
                    continue
                # Other status codes: log and return empty
                logger.error(
                    "Unexpected HTTP %d for %s: %s",
                    resp.status_code, asset[:16], resp.text[:120],
                )
                self.api_errors += 1
                return []
            except (requests.Timeout, requests.ConnectionError) as e:
                delay = 2 ** (attempt + 1)
                logger.warning("%s for %s; retrying in %ds", e, asset[:16], delay)
                time.sleep(delay)

        self.api_errors += 1
        logger.error("Max retries exceeded for %s", asset[:16])
        return []

    def get_history(
        self, asset: str, start_ts: int, end_ts: int
    ) -> list[dict]:
        """Get all price history points for an asset in [start_ts, end_ts].

        Automatically splits the request into <=6-day windows to stay under
        the API's 7-day limit. Concatenates and deduplicates results.

        Returns list of {"t": unix_ts, "p": price} dicts, sorted by t ascending.
        """
        if end_ts <= start_ts:
            return []

        all_points = []
        for window_start, window_end in self._history_windows(start_ts, end_ts):
            points = self._fetch_window(asset, window_start, window_end)
            all_points.extend(points)

        # Deduplicate by timestamp (overlapping windows could double-count)
        seen = set()
        deduped = []
        for p in sorted(all_points, key=lambda x: x.get("t", 0)):
            t = p.get("t")
            if t is None or t < start_ts or t > end_ts:
                continue
            if t in seen:
                continue
            seen.add(t)
            deduped.append(p)
        return deduped

    def get_price_at(
        self,
        asset: str,
        target_ts: int,
        search_window_seconds: int = 7 * 86400,
        condition_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Get the next approximate price observation at or after target_ts.

        Returns the first observed price >= target_ts within search_window_seconds.

        Resolution order:
            1. Try the approximate prices-history endpoint.
            2. If prices-history returns no points in the window, fall back to
               the data-api `/trades?market=...` endpoint and use the first
               actual recorded trade at or after target_ts. (This recovers
               the ~33% of 2025 markets that prices-history doesn't index;
               see R9 in REBUILD_PLAN.md.)

        Args:
            asset: Polymarket asset/token id (long decimal string).
            target_ts: Unix timestamp at which the follower wants a fill.
            search_window_seconds: How far forward to look for a price.
            condition_id: Optional 0x-prefixed conditionId for the market.
                Improves the trades-fallback hit rate; if not provided, the
                fallback is queried by asset id alone.

        Returns: {"t": unix_ts, "p": price, "source": "history"|"trades"} or None.
        """
        # ── Primary: prices-history ──
        window_end = target_ts + search_window_seconds
        points = self.get_history(asset, target_ts, window_end)
        for p in points:
            if p["t"] >= target_ts:
                return {"t": p["t"], "p": p["p"], "source": "history"}

        # ── Fallback: data-api /trades ──
        self.trades_fallback_used += 1
        trade = self._first_trade_at_or_after(
            asset, target_ts, search_window_seconds, condition_id=condition_id
        )
        if trade is None:
            return None
        self.trades_fallback_succeeded += 1
        return {"t": trade["t"], "p": trade["p"], "source": "trades"}

    # ── /trades fallback helpers ─────────────────────────────────────────

    def _trades_cache_path(self, market_id: str) -> str:
        """All trades for a market live in one cache file (by market id).

        Markets resolve once; the trade history is therefore append-only and
        can be cached by market id alone (no time-window slicing needed).
        """
        h = hashlib.sha256(market_id.encode()).hexdigest()[:16]
        # v3 preserves target asset IDs and never caches transient HTTP
        # failures. v2 empty records may have been written after such failures.
        return os.path.join(self.trades_cache_dir, f"{h}_v3.json")

    def _fetch_trades_for_market(
        self, market_id: str
    ) -> list[dict]:
        """Fetch all available trades for a market via /trades?market=...

        Cached on disk per market_id. Returns a sorted-ascending-by-timestamp
        list preserving timestamp, price, side, outcome, and exact asset ID.
        """
        cache_path = self._trades_cache_path(market_id)
        if _cache_exists(cache_path):
            self.trades_cache_hits += 1
            return _load_cache(cache_path)

        self.trades_cache_misses += 1
        if self.offline:
            raise FileNotFoundError(
                f"offline trades cache miss: {cache_path}"
            )
        all_trades: list[dict] = []
        offset = 0
        stable_collection = True
        while True:
            batch = None
            terminal_status = False
            for attempt in range(self.max_retries):
                self._wait_rate_limit()
                try:
                    resp = self._session.get(
                        f"{DATA_API_BASE}/trades",
                        params={
                            "market": market_id,
                            "limit": TRADES_PAGE_SIZE,
                            "offset": offset,
                        },
                        timeout=self.timeout,
                    )
                except requests.RequestException as error:
                    if attempt + 1 < self.max_retries:
                        delay = 2 ** (attempt + 1)
                        logger.warning(
                            "trades fallback exception for %s; retrying in %ds: %s",
                            market_id[:16],
                            delay,
                            error,
                        )
                        time.sleep(delay)
                        continue
                    stable_collection = False
                    self.api_errors += 1
                    logger.warning(
                        "trades fallback failed for %s after retries: %s",
                        market_id[:16],
                        error,
                    )
                    break
                if resp.status_code == 200:
                    try:
                        batch = resp.json()
                    except Exception as error:
                        stable_collection = False
                        self.api_errors += 1
                        logger.warning(
                            "trades fallback invalid JSON for %s: %s",
                            market_id[:16],
                            error,
                        )
                    break
                if resp.status_code == 400:
                    terminal_status = True
                    batch = []
                    break
                if resp.status_code in (408, 425, 429) or resp.status_code >= 500:
                    if attempt + 1 < self.max_retries:
                        delay = 2 ** (attempt + 1)
                        logger.warning(
                            "trades fallback HTTP %d for %s; retrying in %ds",
                            resp.status_code,
                            market_id[:16],
                            delay,
                        )
                        time.sleep(delay)
                        continue
                stable_collection = False
                self.api_errors += 1
                logger.warning(
                    "trades fallback HTTP %d for %s; not caching",
                    resp.status_code,
                    market_id[:16],
                )
                break
            if batch is None or terminal_status:
                break
            if not isinstance(batch, list):
                stable_collection = False
                self.api_errors += 1
                logger.warning(
                    "trades fallback returned %s for %s; not caching",
                    type(batch).__name__,
                    market_id[:16],
                )
                break
            if not batch:
                break
            for t in batch:
                ts = t.get("timestamp")
                price = t.get("price")
                if ts is None or price is None:
                    continue
                try:
                    all_trades.append({
                        "t": int(ts),
                        "p": float(price),
                        "side": t.get("side", ""),
                        "outcome": t.get("outcome", ""),
                        "asset": str(t.get("asset", "")),
                        "conditionId": t.get("conditionId"),
                        "transactionHash": t.get("transactionHash"),
                    })
                except (TypeError, ValueError):
                    continue
            if len(batch) < TRADES_PAGE_SIZE:
                break
            offset += TRADES_PAGE_SIZE
            if offset >= TRADES_MAX_OFFSET:
                break

        # Sort ascending by timestamp for deterministic lookup
        all_trades.sort(key=lambda x: x["t"])
        if stable_collection:
            _dump_cache(cache_path, all_trades)
        return all_trades

    def _first_trade_at_or_after(
        self,
        asset: str,
        target_ts: int,
        search_window_seconds: int,
        condition_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Find the first trade at or after target_ts for this market.

        Tries `condition_id` first if provided and filters to the exact target
        asset; falls back to an asset-id query without accepting unidentified
        trades from the complementary outcome token.
        """
        # Helper: search a sorted trade list for first entry with t >= target.
        def _search(trades: list[dict]) -> Optional[dict]:
            ts_list = [t["t"] for t in trades]
            idx = bisect.bisect_left(ts_list, target_ts)
            if idx < len(trades):
                t = trades[idx]
                if t["t"] <= target_ts + search_window_seconds:
                    return t
            return None

        # Try conditionId first if provided (more general — hits both outcomes)
        if condition_id:
            trades = self._fetch_trades_for_market(condition_id)
            exact_asset = [
                trade
                for trade in trades
                if str(trade.get("asset", "")) == str(asset)
            ]
            t = _search(exact_asset)
            if t is not None:
                return t
        # Fall back to asset-id query
        trades = self._fetch_trades_for_market(asset)
        exact_asset = [
            trade
            for trade in trades
            if str(trade.get("asset", "")) == str(asset)
        ]
        return _search(exact_asset)

    # ── Parallel cache prefetch ─────────────────────────────────────────────

    def prefetch_for_events(
        self,
        events,
        delta_seconds: int,
        search_window_seconds: int = 7 * 86400,
        workers: int = 16,
        prefetch_trades_fallback: bool = True,
    ) -> dict:
        """Pre-warm the on-disk cache for all (asset, entry_ts) pairs in `events`.

        The simulator's per-event walk is single-threaded, but the oracle
        calls inside it are pure network IO — paralleling them ahead of time
        turns a multi-hour serial walk into a CPU-bound walk over a hot cache.

        Phase A: For each unique (asset, window) implied by entry_ts =
        event["ts"] + delta_seconds, fetch the prices-history window in
        parallel. Cache files are written atomically per (asset, day-start,
        day-end), so concurrent writes for *different* windows are safe; the
        only contention is `_wait_rate_limit`, which is now lock-guarded.

        Phase B (optional): For each unique market whose primary window came
        back empty (i.e. prices-history doesn't cover it), parallel-fetch the
        /trades fallback by conditionId.

        Args:
            events: iterable of dicts with at least "ts", "asset"; optionally
                "conditionId" (improves trades-fallback hit rate).
            delta_seconds: offset added to event["ts"] to compute entry_ts.
            search_window_seconds: must match the value passed to get_price_at.
            workers: thread-pool size for parallel fetches.
            prefetch_trades_fallback: also prefetch the trades cache for
                markets whose prices-history is empty.

        Returns: stats dict {phase_a_total, phase_a_misses, phase_a_seconds,
                              phase_b_total, phase_b_misses, phase_b_seconds}.
        """
        t_start = time.monotonic()

        # Phase A planning: enumerate every (asset, window_start, window_end)
        # tuple `get_history` would request for these events.
        needed_ph: set[tuple[str, int, int]] = set()
        # Track one (target_ts, condition_id) per asset for Phase B.
        per_asset: dict[str, tuple[int, Optional[str]]] = {}
        for ev in events:
            asset = ev.get("asset")
            if not asset:
                continue
            target_ts = int(ev["ts"]) + int(delta_seconds)
            cid = ev.get("conditionId")
            if asset not in per_asset:
                per_asset[asset] = (target_ts, cid)
            window_end = target_ts + search_window_seconds
            needed_ph.update(
                (asset, start, end)
                for start, end in self._history_windows(target_ts, window_end)
            )

        phase_a_total = len(needed_ph)
        # Filter to actual misses. Use the gz-aware existence check so a
        # cache populated as .json.gz (the current write format) is not
        # mistakenly treated as a miss and re-fetched.
        ph_misses = [
            (a, s, e) for (a, s, e) in needed_ph
            if not _cache_exists(self._cache_path(a, s, e))
        ]
        phase_a_misses = len(ph_misses)
        logger.info(
            "Prefetch Phase A: %d unique prices-history windows, %d cache misses to fetch",
            phase_a_total, phase_a_misses,
        )

        t_a = time.monotonic()
        if ph_misses:
            done = 0
            log_every = max(500, phase_a_misses // 20)
            with ThreadPoolExecutor(max_workers=workers) as exe:
                futures = [
                    exe.submit(self._fetch_window, a, s, e)
                    for (a, s, e) in ph_misses
                ]
                for fut in as_completed(futures):
                    done += 1
                    try:
                        fut.result()
                    except Exception as e:
                        logger.warning("Phase A fetch err: %s", e)
                    if done % log_every == 0:
                        logger.info(
                            "  Phase A: %d/%d (%.0f%%)",
                            done, phase_a_misses, 100 * done / phase_a_misses,
                        )
        phase_a_seconds = time.monotonic() - t_a
        logger.info("Prefetch Phase A done in %.1fs", phase_a_seconds)

        phase_b_total = 0
        phase_b_misses = 0
        phase_b_seconds = 0.0

        if prefetch_trades_fallback:
            # Phase B planning: a market needs trades-fallback iff its primary
            # prices-history window has zero points. We check only the first
            # (target_ts, target_ts + MAX_WINDOW_SECONDS) sub-window since the
            # follower fills near target_ts anyway.
            markets_to_prefetch: list[str] = []
            for asset, (target_ts, cid) in per_asset.items():
                windows = self._history_windows(
                    target_ts,
                    target_ts + search_window_seconds,
                )
                if not windows:
                    continue
                first_start, first_end = windows[0]
                cache_path = self._cache_path(asset, first_start, first_end)
                has_data = False
                if _cache_exists(cache_path):
                    try:
                        if _load_cache(cache_path):
                            has_data = True
                    except Exception:
                        pass
                if has_data:
                    continue
                market_id = cid if cid else asset
                trades_cp = self._trades_cache_path(market_id)
                if _cache_exists(trades_cp):
                    continue
                markets_to_prefetch.append(market_id)

            # Deduplicate (conditionId is shared by both outcome assets).
            markets_to_prefetch = sorted(set(markets_to_prefetch))
            phase_b_total = len(per_asset)
            phase_b_misses = len(markets_to_prefetch)
            logger.info(
                "Prefetch Phase B: %d markets need trades-fallback "
                "(out of %d unique assets seen)",
                phase_b_misses, phase_b_total,
            )

            t_b = time.monotonic()
            if markets_to_prefetch:
                done = 0
                log_every = max(100, phase_b_misses // 20)
                with ThreadPoolExecutor(max_workers=workers) as exe:
                    futures = [
                        exe.submit(self._fetch_trades_for_market, mid)
                        for mid in markets_to_prefetch
                    ]
                    for fut in as_completed(futures):
                        done += 1
                        try:
                            fut.result()
                        except Exception as e:
                            logger.warning("Phase B fetch err: %s", e)
                        if done % log_every == 0:
                            logger.info(
                                "  Phase B: %d/%d (%.0f%%)",
                                done, phase_b_misses,
                                100 * done / phase_b_misses,
                            )
            phase_b_seconds = time.monotonic() - t_b
            logger.info("Prefetch Phase B done in %.1fs", phase_b_seconds)

        total_seconds = time.monotonic() - t_start
        logger.info("Prefetch total: %.1fs", total_seconds)
        return {
            "phase_a_total": phase_a_total,
            "phase_a_misses": phase_a_misses,
            "phase_a_seconds": round(phase_a_seconds, 1),
            "phase_b_total": phase_b_total,
            "phase_b_misses": phase_b_misses,
            "phase_b_seconds": round(phase_b_seconds, 1),
            "total_seconds": round(total_seconds, 1),
        }


    def stats(self) -> dict:
        """Return cache hit/miss/error counts since client creation."""
        total = self.cache_hits + self.cache_misses
        hit_rate = self.cache_hits / total if total > 0 else 0
        trades_total = self.trades_cache_hits + self.trades_cache_misses
        trades_hit_rate = (self.trades_cache_hits / trades_total) if trades_total > 0 else 0
        fallback_success_rate = (
            self.trades_fallback_succeeded / self.trades_fallback_used
            if self.trades_fallback_used > 0 else 0
        )
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "api_errors": self.api_errors,
            "hit_rate": round(hit_rate, 4),
            "trades_fallback_used": self.trades_fallback_used,
            "trades_fallback_succeeded": self.trades_fallback_succeeded,
            "trades_fallback_success_rate": round(fallback_success_rate, 4),
            "trades_cache_hits": self.trades_cache_hits,
            "trades_cache_misses": self.trades_cache_misses,
            "trades_cache_hit_rate": round(trades_hit_rate, 4),
        }
