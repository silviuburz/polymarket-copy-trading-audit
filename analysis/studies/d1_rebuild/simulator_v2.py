"""
Leader-Follower Simulator With Explicit Resolution Clocks
==========================================================

Leader-follower backtest for the copy-trading question on Polymarket. The
simulator walks leader trade events in chronological order. Strict temporal
separation is available only in ``condition_map`` mode, which places outcomes
on a common condition-level resolution clock. The legacy wallet-timestamp mode
is retained to reproduce old artifacts and must not be described as
look-ahead-free. The follower enters at T+Δ, holds to resolution, and realizes
PnL from the resolved outcome.

CORE DESIGN
-----------

1. **Chronological walk.** Each leader BUY trade is processed at its
   actual `timestamp`.

2. **Strict-before-T scoreboard.** In ``condition_map`` mode, when the leader pool is refreshed
   (once per UTC day by default), each candidate's trailing window is
   pruned to `[T - lookback, T)` and a metric (Brier, win-rate, or
   PnL) is computed. Top-K leaders form the active pool.

3. **Follower entry price.** Follower enters at T+Δ. Three oracle paths
   are supported:
    - approximate `prices-history` observation (preferred): `PriceHistoryClient.get_price_at`.
   - `data-api/trades` fallback: when prices-history returns nothing.
     - Legacy-only near-resolution outcome fallback. Corrected condition-map
         runs require a timestamped pre-resolution observation and never use the
         final outcome as an entry quote.

4. **Hold to resolution.** This is a modeling choice. WI-197 estimates that
    79.293% of positions and 76.007% of notional were held to resolution.
   PnL = shares × outcome − cost, where outcome ∈ {0, 1}.

5. **Configurable same-market follow cap.** The legacy policy follows at
    most once per (market, outcome side) across the pool. The alternative
    `leader_market_side` scope applies that cap separately to each leader.

USAGE
-----
    # Synthetic validation (calibrated no-skill universe)
    python simulator_v2.py --traders_dir ../../data/traders_synthetic_calibrated

    # Real data
    python simulator_v2.py --traders_dir ../../data/traders --use_real_prices

VALIDATION
----------

The simulator is validated on a calibrated synthetic fixture
(`synthetic_fixture_v2.py`: outcome ~ Bernoulli(p_star), trader entry
price drawn around p_star). On this fixture the strict-separation
simulator returns within ±2% of zero (specifically +0.33% at n=791
follows on the default seed); that bounds the residual look-ahead.

A heteroskill fixture (`synthetic_fixture_heteroskill.py`: 30% of
traders carry a +5pp predictive edge, 70% are no-skill) validates
leader-selection accuracy: the simulator's top-K pool contains 23%
skilled traders against a 30% population baseline, vs. 0% under a
naive look-ahead-using simulator.
"""

from __future__ import annotations

import argparse
import bisect
import json
import logging
import os
import re
import sys
import unicodedata
from collections import defaultdict
from typing import Optional


logger = logging.getLogger("simulator_v2")

RESOLUTION_MODES = ("legacy_wallet_timestamp", "condition_map")


def _condition_records(payload: dict | None) -> dict[str, dict]:
    """Return condition records keyed by normalized condition ID."""
    if payload is None:
        return {}
    records = payload.get("conditions", payload)
    if not isinstance(records, dict):
        raise ValueError("condition_resolution_map must contain a 'conditions' object")
    if payload.get("schema_version") == 2:
        return records
    return {
        str(condition_id).lower(): record
        for condition_id, record in records.items()
        if isinstance(record, dict)
    }


def _condition_resolution_ts(record: dict | None) -> Optional[int]:
    if not record or record.get("usable_for_simulation") is False:
        return None
    try:
        timestamp = int(record["resolution_ts"])
    except (KeyError, TypeError, ValueError):
        return None
    return timestamp if timestamp > 0 else None


def _canonical_outcome_label(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value)).casefold()
    normalized = normalized.replace("'", "").replace("’", "")
    return " ".join(re.findall(r"[a-z0-9]+", normalized))


def _condition_outcome(
    record: dict | None,
    outcome_side: str,
    outcome_index=None,
) -> Optional[float]:
    """Resolve one side from a condition-map outcome vector."""
    if not record or record.get("usable_for_simulation") is False:
        return None
    outcomes = record.get("outcomes")
    value = None
    if isinstance(outcomes, dict):
        if outcome_side in outcomes:
            value = outcomes[outcome_side]
        else:
            normalized_side = str(outcome_side).casefold()
            matches = [
                candidate
                for label, candidate in outcomes.items()
                if str(label).casefold() == normalized_side
            ]
            if not matches:
                canonical_side = _canonical_outcome_label(outcome_side)
                matches = [
                    candidate
                    for label, candidate in outcomes.items()
                    if _canonical_outcome_label(label) == canonical_side
                ]
            if len(matches) == 1:
                value = matches[0]
    if outcome_index is not None and record.get("outcomes_by_index") is not None:
        indexed = record.get("outcomes_by_index")
        try:
            index = int(outcome_index)
            if index < 0 or str(index) != str(outcome_index):
                return None
            indexed_value = float(indexed[index])
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            return None
        if value is not None:
            try:
                if float(value) != indexed_value:
                    return None
            except (TypeError, ValueError):
                return None
        value = indexed_value
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if numeric in (0.0, 1.0) else None


# ── Data loading ─────────────────────────────────────────────────────────────

def load_traders(traders_dir: str) -> list[dict]:
    """Load all per-trader files from `traders_dir`.

    Accepts both raw `.json` and gzipped `.json.gz` (produced by
    `analysis/collectors/compact_trader_files.py`). When both forms
    exist for the same wallet, the gzipped form is preferred and the
    raw form is skipped (avoids double-counting).
    """
    import gzip
    all_files = os.listdir(traders_dir)
    gz_files = [f for f in all_files if f.endswith(".json.gz")]
    json_files = [f for f in all_files if f.endswith(".json")]
    # Skip raw .json when a .json.gz exists for the same stem
    gz_stems = {f[:-len(".json.gz")] for f in gz_files}
    json_files = [f for f in json_files if f[:-len(".json")] not in gz_stems]

    traders = []
    for fname in gz_files + json_files:
        path = os.path.join(traders_dir, fname)
        try:
            if fname.endswith(".json.gz"):
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    traders.append(json.load(f))
            else:
                with open(path, "r", encoding="utf-8") as f:
                    traders.append(json.load(f))
        except Exception as e:
            logger.warning("Could not load %s: %s", fname, e)
    return traders


def load_condition_resolution_map(
    path: str,
    condition_ids: set[str] | None = None,
) -> dict:
    """Load all condition records, or stream only a requested subset."""
    import gzip
    if condition_ids is not None:
        import ijson

        requested = {str(condition_id).lower() for condition_id in condition_ids}
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rb") as file:
            schema_version = next(ijson.items(file, "schema_version"), None)
        records = {}
        with opener(path, "rb") as file:
            for condition_id, record in ijson.kvitems(
                file,
                "conditions",
                use_float=True,
            ):
                normalized = str(condition_id).lower()
                if normalized in requested and isinstance(record, dict):
                    records[normalized] = record
        return {
            "schema_version": schema_version,
            "conditions": records,
            "subset_requested_conditions": len(requested),
            "subset_found_conditions": len(records),
        }
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            payload = json.load(file)
    else:
        with open(path, "r", encoding="utf-8") as file:
            payload = json.load(file)
    if not isinstance(payload.get("conditions"), dict):
        raise ValueError(f"condition map has no 'conditions' object: {path}")
    return payload


# ── Real-data price oracle (Day 7 wiring) ────────────────────────────────────

def make_execution_price_oracle(price_client):
    """Return the exact-token history/trade execution-price lookup."""
    def oracle(event: dict, entry_ts: int):
        asset = event.get("asset")
        condition_id = event.get("conditionId")
        if not asset:
            return None
        result = price_client.get_price_at(
            asset,
            entry_ts,
            condition_id=condition_id,
        )
        if result is None:
            return None
        source = result.get("source", "history")
        return {
            "p": result.get("p"),
            "t": result.get("t"),
            "source": (
                "oracle_history"
                if source == "history"
                else "oracle_trades_fallback"
            ),
        }

    return oracle


def make_real_price_oracle(
    price_client,
    traders=None,
    prebuilt_resolutions=None,
    condition_resolution_map: dict | None = None,
    resolution_mode: str = "legacy_wallet_timestamp",
):
    """Build a price_oracle callable backed by `PriceHistoryClient`.

    Implements the WI-47 near-resolution caveat: when prices-history
    returns no point at `entry_ts` AND `entry_ts >= resolution_ts`, fall
    back to the realized outcome (0.0 or 1.0). This is the documented
    semantic from `sanity_near_resolution.py`: post-resolution market
    data persists at most ~1 hour, then disappears.

    Args:
        price_client: a `PriceHistoryClient` instance.
        traders: optional iterable of trader dicts. If provided, the
            factory builds the (wallet, cid, outcome_side) -> {ts, outcome}
            legacy wallet-timestamp lookup itself. **Not memory-friendly for large pools**
            because it holds the full traders list during construction.
        prebuilt_resolutions: optional dict keyed by (wallet, cid, outcome_side)
            with values {"ts": int, "outcome": float}. Use this when the
            caller has already streamed through traders and built the dict
            (e.g. wi60_preflight.py). Mutually exclusive with `traders`.
        condition_resolution_map: condition-level clock/outcome artifact.
            Required in ``condition_map`` mode.
        resolution_mode: ``legacy_wallet_timestamp`` or ``condition_map``.

    Returns a callable `(event, entry_ts) -> Optional[dict]` returning
    {"p": float, "source": str} or None.
    """
    if resolution_mode not in RESOLUTION_MODES:
        raise ValueError(f"Unknown resolution_mode: {resolution_mode!r}")
    condition_records = _condition_records(condition_resolution_map)
    if resolution_mode == "condition_map" and not condition_records:
        raise ValueError(
            "condition_resolution_map is required when resolution_mode='condition_map'"
        )
    if prebuilt_resolutions is not None:
        resolutions = prebuilt_resolutions
    else:
        # Pre-build a per-(wallet, conditionId, outcome_side) -> resolution lookup.
        resolutions = {}
        if traders is not None:
            for t in traders:
                wallet = t.get("wallet", "")
                for pos in t.get("closed_positions", []):
                    cid = pos.get("conditionId")
                    outcome_side = pos.get("outcome", "")
                    if cid is None:
                        continue
                    try:
                        resolution_ts = int(pos["timestamp"])
                        outcome_value = 1.0 if float(pos["curPrice"]) >= 0.95 else 0.0
                    except (KeyError, TypeError, ValueError):
                        continue
                    resolutions[(wallet, cid, outcome_side)] = {
                        "ts": resolution_ts,
                        "outcome": outcome_value,
                    }
    execution_oracle = make_execution_price_oracle(price_client)

    def oracle(event: dict, entry_ts: int):
        """Return {"p": float, "t": int|None, "source": str} or None.

        `t` is the unix timestamp at which the returned price was actually
        observed. For the prices-history primary path this is the next
        tick at or after `entry_ts` (may equal `entry_ts` if a tick exists
        exactly at that time, else the next available tick within the
        7-day search window). For the near-resolution-outcome fallback,
        `t` is the resolution timestamp. The simulator records this so the
        oracle lag distribution can be audited downstream.
        """
        cid = event.get("conditionId")
        # Primary: approximate prices-history observation (with /trades
        # fallback baked into the client).
        result = execution_oracle(event, entry_ts)
        if result is not None:
            return result
        # The legacy near-resolution fallback fabricates a quote from the final
        # outcome. Corrected mode never does this: if no pre-resolution price
        # observation exists, the follow event is not executable.
        outcome_side = event.get("outcome_side", "")
        if resolution_mode == "legacy_wallet_timestamp":
            wallet = event.get("wallet", "")
            res = resolutions.get((wallet, cid, outcome_side))
            if res and entry_ts >= res["ts"]:
                return {
                    "p": res["outcome"],
                    "t": int(res["ts"]),
                    "source": "near_resolution_outcome",
                }
        return None

    return oracle


# ── Brier scoring ────────────────────────────────────────────────────────────

def brier_score(positions: list[dict]) -> Optional[float]:
    """Mean Brier score across resolved positions (lower = more skilled).

    Brier = (avgPrice − outcome)^2, averaged.
    `outcome` is 1 if the trader's side won (curPrice >= 0.95), else 0.
    Returns None if no positions.
    """
    if not positions:
        return None
    s = 0.0
    n = 0
    for p in positions:
        avg = p.get("avgPrice")
        cur = p.get("curPrice")
        if avg is None or cur is None:
            continue
        outcome = 1.0 if cur >= 0.95 else 0.0
        s += (avg - outcome) ** 2
        n += 1
    return s / n if n > 0 else None


# ── Random-pool median trailing-Brier oracle ────────────────────────────────

def make_random_pool_median_brier(
    random_pool_traders: list[dict],
    lookback_days: int = 90,
    min_resolved: int = 10,
    condition_resolution_map: dict | None = None,
    resolution_mode: str = "legacy_wallet_timestamp",
):
    """Build a callable `now_ts -> median trailing-Brier` over the random pool.

    For a fair leader-selection diagnostic, we compare the trailing-Brier of
    the leader followed at time T to the median trailing-Brier of the
    random-pool population at the same T, computed under the same lookback
    and min-resolved policy as the simulator's scoreboard. This lets us
    answer: "of the leaders the simulator picked, what fraction had a
    trailing-Brier below a typical random-pool wallet at the same moment?"

    Implementation: pre-build, per random-pool wallet, the sorted resolution
    timestamps and per-resolution Brier contributions. At query time T,
    binary-search each wallet's array for the lookback window, compute the
    mean Brier, and take the population median.
    """
    if resolution_mode not in RESOLUTION_MODES:
        raise ValueError(f"Unknown resolution_mode: {resolution_mode!r}")
    condition_records = _condition_records(condition_resolution_map)
    if resolution_mode == "condition_map" and not condition_records:
        raise ValueError(
            "condition_resolution_map is required when resolution_mode='condition_map'"
        )

    # Per-wallet (sorted resolution_ts, brier) arrays
    wallet_data: dict[str, tuple[list[int], list[float]]] = {}
    for t in random_pool_traders:
        wallet = t.get("wallet", "")
        ts_arr: list[int] = []
        b_arr: list[float] = []
        for pos in t.get("closed_positions", []):
            try:
                avg = float(pos["avgPrice"])
            except (KeyError, TypeError, ValueError):
                continue
            if resolution_mode == "condition_map":
                condition_id = str(pos.get("conditionId", ""))
                record = condition_records.get(condition_id.lower())
                rt = _condition_resolution_ts(record)
                outcome = _condition_outcome(
                    record,
                    str(pos.get("outcome", "")),
                    pos.get("outcomeIndex"),
                )
                if rt is None or outcome is None:
                    continue
            else:
                try:
                    rt = int(pos["timestamp"])
                    cur = float(pos["curPrice"])
                except (KeyError, TypeError, ValueError):
                    continue
                outcome = 1.0 if cur >= 0.95 else 0.0
            ts_arr.append(rt)
            b_arr.append((avg - outcome) ** 2)
        if not ts_arr:
            continue
        # Sort by ts
        order = sorted(range(len(ts_arr)), key=lambda i: ts_arr[i])
        ts_arr = [ts_arr[i] for i in order]
        b_arr = [b_arr[i] for i in order]
        wallet_data[wallet] = (ts_arr, b_arr)

    def median_brier(now_ts: int) -> Optional[float]:
        cutoff_lo = now_ts - lookback_days * 86400
        cutoff_hi = now_ts
        per_wallet_means: list[float] = []
        for ts_arr, b_arr in wallet_data.values():
            lo = bisect.bisect_left(ts_arr, cutoff_lo)
            hi = bisect.bisect_left(ts_arr, cutoff_hi)
            if hi - lo < min_resolved:
                continue
            window = b_arr[lo:hi]
            per_wallet_means.append(sum(window) / len(window))
        if not per_wallet_means:
            return None
        per_wallet_means.sort()
        m = len(per_wallet_means)
        if m % 2:
            return per_wallet_means[m // 2]
        return 0.5 * (per_wallet_means[m // 2 - 1] + per_wallet_means[m // 2])

    return median_brier


# ── Simulator core ───────────────────────────────────────────────────────────

class SimulatorV2:
    """Rebuilt simulator with explicit legacy and common-clock modes.

    Parameters mirror the locked spec from REBUILD_PLAN.md.
    """

    def __init__(
        self,
        k: int = 10,
        lookback_days: int = 90,
        min_resolved: int = 10,
        warmup_days: int = 90,
        delta_seconds: int = 3600,           # T+Δ; default = 1 hour
        bid_ask_premium: float = 0.01,        # +1¢ ask
        position_size: float = 100.0,
        max_follow_per_market: int = 1,
        follow_cap_scope: str = "market_side",
        resolution_mode: str = "legacy_wallet_timestamp",
        # Leader-selection metric: "brier" (default), "win_rate", or "pnl"
        leader_metric: str = "brier",
        # brier_filtered eligibility thresholds (research_design_notes §6)
        filter_min_volume_usd: float = 10_000.0,
        filter_max_fill_price: float = 0.97,
    ):
        self.k = k
        self.lookback_days = lookback_days
        self.min_resolved = min_resolved
        self.warmup_days = warmup_days
        self.delta_seconds = delta_seconds
        self.bid_ask_premium = bid_ask_premium
        self.position_size = position_size
        self.max_follow_per_market = max_follow_per_market
        if follow_cap_scope not in ("market_side", "leader_market_side"):
            raise ValueError(f"Unknown follow_cap_scope: {follow_cap_scope!r}")
        self.follow_cap_scope = follow_cap_scope
        if resolution_mode not in RESOLUTION_MODES:
            raise ValueError(f"Unknown resolution_mode: {resolution_mode!r}")
        self.resolution_mode = resolution_mode
        if leader_metric not in ("brier", "win_rate", "pnl"):
            raise ValueError(f"Unknown leader_metric: {leader_metric!r}")
        self.leader_metric = leader_metric
        self.filter_min_volume_usd = filter_min_volume_usd
        self.filter_max_fill_price = filter_max_fill_price

        # Will be populated during run()
        self.follow_trades: list[dict] = []
        self.resolution_diagnostics: dict = {}

    def _params(self) -> dict:
        return {
            "k": self.k,
            "lookback_days": self.lookback_days,
            "min_resolved": self.min_resolved,
            "warmup_days": self.warmup_days,
            "delta_seconds": self.delta_seconds,
            "bid_ask_premium": self.bid_ask_premium,
            "position_size": self.position_size,
            "max_follow_per_market": self.max_follow_per_market,
            "follow_cap_scope": self.follow_cap_scope,
            "resolution_mode": self.resolution_mode,
            "leader_metric": self.leader_metric,
            "filter_min_volume_usd": self.filter_min_volume_usd,
            "filter_max_fill_price": self.filter_max_fill_price,
        }

    def run(
        self,
        traders,
        price_oracle=None,
        random_pool_median_brier=None,
        prefetch_client=None,
        condition_resolution_map: dict | None = None,
    ) -> dict:
        """Execute the backtest.

        Args:
            traders: list OR streaming iterator of trader dicts (each with
                `trades` and `closed_positions`). The simulator extracts only
                the fields it needs and discards the rest, so an iterator can
                be used to avoid holding all trader files in memory at once.
            price_oracle: callable (event, entry_ts) -> Optional[dict].
                Returns {"p": float, "source": str} or None.
                `event` is the leader trade event dict (has keys `asset`,
                `conditionId`, `outcome_side`, `wallet`, `leader_price`).
                Should return the follower's approximate price observation at
                `entry_ts`, or None if unavailable. If the oracle returns
                None the trade is skipped.
                If price_oracle is None, the follower entry price equals
                the leader's trade price (only valid on synthetic data).
            random_pool_median_brier: optional callable (now_ts) -> Optional[float].
                Returns the median trailing-Brier of the random-pool's leaders
                at time `now_ts`. When provided, the simulator records, per
                follow trade, whether the selected leader's trailing-Brier was
                strictly below this median. The summary then exposes
                `fraction_above_random_pool_median_brier` as a diagnostic of
                the leader-selection step's discriminative power on the same
                clock as the random-pool baseline. Pass None to disable.
            condition_resolution_map: artifact with a ``conditions`` object
                keyed by condition ID. Required when ``resolution_mode`` is
                ``condition_map``. Each usable record must contain a positive
                ``resolution_ts`` and a label-to-binary-value ``outcomes`` map.

        Returns:
            dict with aggregate metrics and per-trade ledger.
        """
        self.follow_trades = []
        if self.resolution_mode == "condition_map" and condition_resolution_map is None:
            raise ValueError(
                "condition_resolution_map is required when resolution_mode='condition_map'"
            )
        condition_records = _condition_records(condition_resolution_map)
        usable_condition_records = sum(
            1
            for record in condition_records.values()
            if _condition_resolution_ts(record) is not None
            and isinstance(record.get("outcomes"), dict)
            and any(
                _condition_outcome(record, str(label)) is not None
                for label in record["outcomes"]
            )
        )
        self.resolution_diagnostics = {
            "resolution_mode": self.resolution_mode,
            "condition_records": len(condition_records),
            "usable_condition_records": usable_condition_records,
            "positions_seen": 0,
            "positions_usable": 0,
            "positions_missing_condition_record": 0,
            "positions_missing_resolution_clock": 0,
            "positions_missing_outcome": 0,
            "follow_events_missing_condition_record": 0,
            "follow_events_missing_resolution_clock": 0,
            "follow_events_missing_outcome": 0,
            "follow_events_entry_not_before_resolution": 0,
            "follow_events_price_timestamp_missing": 0,
            "follow_events_price_before_entry": 0,
            "follow_events_price_not_before_resolution": 0,
            "follow_events_suppressed_by_follow_cap": 0,
        }

        # ----- 1. Build a flat chronological event stream of LEADER TRADES -----
        # `traders` may be a list OR a streaming iterator (see
        # wi60_preflight.py for the streaming path that lets us avoid holding
        # all 1000+ recovered trader files in memory simultaneously).
        # Events stored as tuples (ts, wallet, asset, cid, outcome_side,
        # leader_price, leader_size) rather than dicts — at 7.96M events on
        # full corpus the dict overhead is several GB of peak RSS.
        all_trade_events: list[tuple] = []
        # Build the global resolution stream directly. A separate per-wallet
        # copy doubled peak tuple memory before the same global sort.
        all_resolutions_sorted: list[tuple[int, str, float, float, float]] = []
        # Optional synthetic-fixture ground truth, used only for diagnostics.
        skill_ground_truth: dict[str, bool] = {}
        # Legacy mode keys by wallet; corrected mode reads the common condition
        # record directly. Values retain the timestamp and provenance so each
        # follow ledger records which outcome clock it used.
        flat_resolutions: dict[tuple[str, str, str], dict] = {}
        # Per-conditionId cumulative volume (from BOTH BUYs and SELLs across all
        # observed traders) sorted by timestamp. Used by `mean_brier_filtered`
        # to operationalize the "market with >= filter_min_volume_usd at T"
        # eligibility check. Stored as parallel arrays for binary-search lookup.
        # `cid_trades_for_vol[cid]` = list of (ts, shares, usd_notional) where
        # usd_notional = shares * trade_price. The trade-API `size` field is
        # share quantity; the historical `cumvol_at_T_usd` ledger field was
        # actually a *share* cumulative, so we now record both share and USD
        # cumulatives explicitly under the honest names.
        cid_trades_for_vol: dict[str, list[tuple[int, float, float]]] = defaultdict(list)

        for t in traders:
            wallet = sys.intern(t["wallet"])
            if "_is_skilled" in t:
                skill_ground_truth[wallet] = bool(t["_is_skilled"])
            for trade in t.get("trades", []):
                # Cumulative volume tracking includes both sides.
                cid = trade.get("conditionId")
                if cid:
                    try:
                        ts = int(trade["timestamp"])
                        size = float(trade.get("size", 0))
                        price = float(trade.get("price", 0) or 0)
                        cid_trades_for_vol[sys.intern(cid)].append((ts, size, size * price))
                    except (KeyError, TypeError, ValueError):
                        pass
                if trade.get("side") != "BUY":
                    continue  # Followers replicate buys only
                trade_asset = trade.get("asset")
                trade_cid = trade.get("conditionId")
                if not trade_asset or not trade_cid:
                    continue
                all_trade_events.append((
                    int(trade["timestamp"]),
                    wallet,
                    sys.intern(trade_asset),
                    sys.intern(trade_cid),
                    sys.intern(trade.get("outcome", "")),
                    float(trade["price"]),
                    float(trade.get("size", 0)),
                ))
            for pos in t.get("closed_positions", []):
                self.resolution_diagnostics["positions_seen"] += 1
                try:
                    avg = float(pos["avgPrice"])
                    cid = str(pos["conditionId"])
                    outcome_side = str(pos.get("outcome", ""))
                    # Optional fields for multi-metric leader selection
                    rpnl = float(pos.get("realizedPnl", 0) or 0)
                    bought = float(pos.get("totalBought", 0) or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if self.resolution_mode == "condition_map":
                    record = condition_records.get(cid.lower())
                    if record is None:
                        self.resolution_diagnostics["positions_missing_condition_record"] += 1
                        continue
                    rts = _condition_resolution_ts(record)
                    if rts is None:
                        self.resolution_diagnostics["positions_missing_resolution_clock"] += 1
                        continue
                    outcome = _condition_outcome(
                        record,
                        outcome_side,
                        pos.get("outcomeIndex"),
                    )
                    if outcome is None:
                        self.resolution_diagnostics["positions_missing_outcome"] += 1
                        continue
                else:
                    try:
                        rts = int(pos["timestamp"])
                        cur = float(pos["curPrice"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    outcome = 1.0 if cur >= 0.95 else 0.0
                self.resolution_diagnostics["positions_usable"] += 1
                # Per-resolution metric tuple: (brier, won, return_per_dollar).
                # Used for the trailing-Brier / win-rate / PnL scoreboard.
                # `won` is 1 if the trader profited on this position, else 0
                # (uses realizedPnl when available; falls back to outcome).
                if rpnl > 0:
                    won = 1.0
                elif rpnl < 0:
                    won = 0.0
                else:
                    won = outcome  # zero realizedPnl: defer to outcome
                ret_per_dollar = (rpnl / bought) if bought > 0 else 0.0
                brier = (avg - outcome) ** 2
                all_resolutions_sorted.append(
                    (rts, wallet, brier, won, ret_per_dollar)
                )
                if self.resolution_mode == "legacy_wallet_timestamp":
                    flat_resolutions[(wallet, cid, outcome_side)] = {
                        "outcome": outcome,
                        "resolution_ts": rts,
                        "clock_source": "legacy_wallet_timestamp",
                    }

        # Build sorted (ts, cum_shares, cum_usd) arrays per conditionId for
        # fast lookup. cum_shares is what the v0.8 ledger called
        # `cumvol_at_T_usd` (misnamed); cum_usd is the size*price USD notional
        # cumulative.
        cid_cumvol_index: dict[str, tuple[list[int], list[float], list[float]]] = {}
        for cid, ts_size_list in cid_trades_for_vol.items():
            ts_size_list.sort(key=lambda x: x[0])
            cum_sh = 0.0
            cum_us = 0.0
            ts_arr: list[int] = []
            cum_sh_arr: list[float] = []
            cum_us_arr: list[float] = []
            for ts, sz, usdv in ts_size_list:
                cum_sh += sz
                cum_us += usdv
                ts_arr.append(ts)
                cum_sh_arr.append(cum_sh)
                cum_us_arr.append(cum_us)
            cid_cumvol_index[cid] = (ts_arr, cum_sh_arr, cum_us_arr)
        del cid_trades_for_vol

        # The time-driven advance below uses one global cursor: O(1) per
        # advance and O(N_resolutions) total rather than scanning each wallet.
        all_resolutions_sorted.sort(key=lambda r: r[0])

        # Sort the trade-event stream chronologically. Tuples sort by their
        # first element (ts) by default — no key needed.
        all_trade_events.sort()

        if not all_trade_events:
            return {
                "params": self._params(),
                "n_follow_trades": 0,
                "message": "No buy trades to follow.",
                "resolution_diagnostics": self.resolution_diagnostics,
            }

        n_events = len(all_trade_events)
        logger.info("Walking %d leader-trade events chronologically", n_events)
        progress_every = max(1, n_events // 20)  # 5%, 10%, ...

        # Parallel pre-warm the price-history cache for every (asset, entry_ts)
        # the walk *could* call the oracle for. Turns a network-bound serial
        # walk (~7h on a subsample) into a CPU-bound walk over a hot cache.
        if prefetch_client is not None:
            # all_trade_events is a list of tuples (ts, wallet, asset, cid,
            # outcome_side, leader_price, leader_size). The prefetch client
            # expects dict-like events with `asset`, `ts`, and optional
            # `conditionId` keys — feed it a streamed view rather than
            # materializing another dict list (saves several GB).
            def _event_view():
                for ts, _w, asset, cid, _os, _lp, _ls in all_trade_events:
                    yield {"ts": ts, "asset": asset, "conditionId": cid}
            prefetch_stats = prefetch_client.prefetch_for_events(
                _event_view(),
                delta_seconds=self.delta_seconds,
            )
            logger.info("Prefetch stats: %s", prefetch_stats)

        # ----- 2. Walk the stream, maintaining a non-look-ahead scoreboard -----
        # Single integer cursor into all_resolutions_sorted. Each chronological
        # leader-trade event advances the cursor through any resolutions whose
        # ts < now_ts and incorporates them into the appropriate trailing window.
        resolution_cursor: int = 0
        # Per-wallet trailing window: list of (rts, brier, won, ret_per_dollar).
        # Pruned to [t - lookback, t).
        trailing_window: dict[str, list[tuple[int, float, float, float]]] = defaultdict(list)

        first_ts = all_trade_events[0][0]
        warmup_cutoff = first_ts + self.warmup_days * 86400

        followed_markets: dict[tuple, int] = defaultdict(int)
        leader_set: set[str] = set()
        last_rank_ts: int = -1
        # Trailing-Brier of each currently-active leader (always tracked for
        # the random-pool diagnostic, regardless of the leader_metric used).
        leader_trailing_brier: dict[str, float] = {}

        # Refresh the leader set whenever the day changes (cheap proxy for
        # the daily-refresh policy). Within a day we reuse the set.
        # `leader_metric` selects the scoring axis:
        #   "brier"    -> ascending mean_brier (lower = better)
        #   "win_rate" -> descending win rate
        #   "pnl"      -> descending mean return per dollar
        def _refresh_leaders(now_ts: int):
            nonlocal leader_set, last_rank_ts, leader_trailing_brier
            cutoff = now_ts - self.lookback_days * 86400
            scored: list[tuple[str, float, float, float, int]] = []
            for wallet, win_list in trailing_window.items():
                # Drop entries older than cutoff
                pruned = [(rt, b, w, r) for (rt, b, w, r) in win_list if rt >= cutoff]
                trailing_window[wallet] = pruned
                if len(pruned) < self.min_resolved:
                    continue
                n = len(pruned)
                mean_brier = sum(b for _, b, _, _ in pruned) / n
                win_rate = sum(w for _, _, w, _ in pruned) / n
                mean_ret = sum(r for _, _, _, r in pruned) / n
                scored.append((wallet, mean_brier, win_rate, mean_ret, n))

            metric = self.leader_metric
            if metric == "brier":
                scored.sort(key=lambda x: (x[1], x[0]))
            elif metric == "win_rate":
                scored.sort(key=lambda x: (-x[2], x[0]))
            elif metric == "pnl":
                scored.sort(key=lambda x: (-x[3], x[0]))
            else:
                raise ValueError(f"Unknown leader_metric: {metric!r}")

            top = scored[: self.k]
            leader_set = set(w for w, _, _, _, _ in top)
            # Always store trailing-Brier for the random-pool diagnostic,
            # whichever metric is in use for selection.
            leader_trailing_brier = {w: b for w, b, _, _, _ in top}
            last_rank_ts = now_ts

        for i, event in enumerate(all_trade_events):
            # Unpack the slim tuple. Events are tuples (not dicts) to keep
            # peak RSS down on full-corpus runs; build a small dict only when
            # we have to hand one to the price_oracle below.
            now_ts, wallet, asset, cid, outcome_side, leader_price, leader_size = event
            if i and i % progress_every == 0:
                logger.info(
                    "  progress %d/%d (%.0f%%)  follows_so_far=%d  leaders=%d",
                    i, n_events, 100 * i / n_events,
                    len(self.follow_trades), len(leader_set),
                )

            # 2a. Incorporate mapped outcomes strictly BEFORE now_ts. This is
            # a valid outcome-availability guarantee only in condition_map mode.
            # Single-cursor advance through the global flat sorted resolutions list.
            while (
                resolution_cursor < len(all_resolutions_sorted)
                and all_resolutions_sorted[resolution_cursor][0] < now_ts
            ):
                rts, w, brier, won, ret = all_resolutions_sorted[resolution_cursor]
                trailing_window[w].append((rts, brier, won, ret))
                resolution_cursor += 1

            # 2b. Refresh leader set once per UTC day
            if last_rank_ts < 0 or (now_ts // 86400) != (last_rank_ts // 86400):
                _refresh_leaders(now_ts)

            # 2c. Skip warmup
            if now_ts < warmup_cutoff:
                continue

            # 2d. Decide whether to follow
            if wallet not in leader_set:
                continue
            if self.follow_cap_scope == "leader_market_side":
                mkey = (wallet, cid, outcome_side)
            else:
                mkey = (cid, outcome_side)
            if followed_markets[mkey] >= self.max_follow_per_market:
                self.resolution_diagnostics[
                    "follow_events_suppressed_by_follow_cap"
                ] += 1
                continue

            # 2e. Compute follower entry price
            entry_ts = now_ts + self.delta_seconds
            resolution = None
            resolution_ts = None
            resolution_clock_source = None
            outcome = None
            if self.resolution_mode == "condition_map":
                resolution = condition_records.get(cid.lower())
                if resolution is None:
                    self.resolution_diagnostics["follow_events_missing_condition_record"] += 1
                    continue
                resolution_ts = _condition_resolution_ts(resolution)
                if resolution_ts is None:
                    self.resolution_diagnostics["follow_events_missing_resolution_clock"] += 1
                    continue
                outcome = _condition_outcome(resolution, outcome_side)
                if outcome is None:
                    self.resolution_diagnostics["follow_events_missing_outcome"] += 1
                    continue
                if entry_ts >= resolution_ts:
                    self.resolution_diagnostics["follow_events_entry_not_before_resolution"] += 1
                    continue
                resolution_clock_source = str(
                    resolution.get("clock_source", "condition_map")
                )

            price_source = "leader_price_proxy"
            oracle_price_ts: Optional[int] = None
            if price_oracle is not None:
                oracle_event = {
                    "asset": asset,
                    "conditionId": cid,
                    "outcome_side": outcome_side,
                    "wallet": wallet,
                    "leader_price": leader_price,
                }
                oracle_result = price_oracle(oracle_event, entry_ts)
                if oracle_result is None:
                    # Skip if no price available at T+delta
                    continue
                fill_price = oracle_result["p"]
                price_source = oracle_result.get("source", "oracle")
                # `t` is the actual timestamp the oracle observed the price
                # at (may be later than entry_ts if the next price-history
                # tick is sparse. Legacy mode may also report the wallet-row
                # timestamp for its outcome fallback; corrected mode rejects
                # that fallback and any observation at/after resolution.
                try:
                    oracle_price_ts = int(oracle_result["t"]) if oracle_result.get("t") is not None else None
                except (TypeError, ValueError):
                    oracle_price_ts = None
                if fill_price is None:
                    continue
                if self.resolution_mode == "condition_map" and oracle_price_ts is None:
                    self.resolution_diagnostics["follow_events_price_timestamp_missing"] += 1
                    continue
                if oracle_price_ts is not None and oracle_price_ts < entry_ts:
                    self.resolution_diagnostics["follow_events_price_before_entry"] += 1
                    continue
                if (
                    self.resolution_mode == "condition_map"
                    and oracle_price_ts is not None
                    and oracle_price_ts >= resolution_ts
                ):
                    self.resolution_diagnostics["follow_events_price_not_before_resolution"] += 1
                    continue
            else:
                fill_price = leader_price
            # Capture the pre-premium mid for the brier_filtered eligibility check
            mid_price = float(fill_price)
            # Apply the additive premium without a boundary subsidy. A fill
            # above the contract's maximum payout is economically infeasible;
            # the historical `min(..., 0.99)` implementation instead improved
            # the quoted price for near-certain favorites and created a large
            # artificial pile-up at 0.99.
            fill_price = fill_price + self.bid_ask_premium
            if fill_price <= 0 or fill_price > 1:
                continue

            # 2f. Look up resolution (only used for follower PnL realization;
            # never used in leader selection). Corrected mode joins by common
            # condition-side, independently of any wallet's position row.
            if self.resolution_mode == "legacy_wallet_timestamp":
                resolution = flat_resolutions.get((wallet, cid, outcome_side))
                if resolution is None:
                    self.resolution_diagnostics["follow_events_missing_outcome"] += 1
                    continue
                outcome = resolution["outcome"]
                resolution_ts = resolution["resolution_ts"]
                resolution_clock_source = resolution["clock_source"]
            if outcome is None:
                # Position not resolved (still open) — exclude from PnL aggregate
                continue

            shares = self.position_size / fill_price
            pnl = shares * outcome - self.position_size

            # Per-trade Brier (calibration of the followed signal)
            trade_brier = (fill_price - outcome) ** 2

            # Cumulative volume on this market at decision time T (used by
            # brier_filtered eligibility). Binary-search the conditionId
            # cumvol index for the largest ts <= now_ts.
            cumvol_shares = 0.0
            cumvol_usd = 0.0
            cid_idx = cid_cumvol_index.get(cid)
            if cid_idx is not None:
                ts_arr, cum_sh_arr, cum_us_arr = cid_idx
                pos = bisect.bisect_right(ts_arr, now_ts)
                if pos > 0:
                    cumvol_shares = cum_sh_arr[pos - 1]
                    cumvol_usd = cum_us_arr[pos - 1]

            # Random-pool diagnostic: was the followed leader's trailing-Brier
            # strictly lower (better) than the random-pool median at T?
            leader_b = leader_trailing_brier.get(wallet)
            rp_median = (
                random_pool_median_brier(now_ts)
                if random_pool_median_brier is not None else None
            )
            leader_below_rp_median: Optional[bool] = None
            if leader_b is not None and rp_median is not None:
                leader_below_rp_median = leader_b < rp_median

            self.follow_trades.append({
                "trade_ts": now_ts,
                "entry_ts": entry_ts,
                "oracle_price_ts": oracle_price_ts,
                "oracle_lag_seconds": (
                    int(oracle_price_ts - entry_ts)
                    if oracle_price_ts is not None else None
                ),
                "leader_wallet": wallet,
                "conditionId": cid,
                "outcome_side": outcome_side,
                "leader_price": leader_price,
                "follower_mid_price": round(mid_price, 6),
                "follower_fill_price": round(fill_price, 6),
                "price_source": price_source,
                "outcome": outcome,
                "resolution_ts": resolution_ts,
                "resolution_clock_source": resolution_clock_source,
                "follower_pnl": round(pnl, 4),
                "follower_return_pct": round(100 * pnl / self.position_size, 4),
                "trade_brier": round(trade_brier, 6),
                # `cumvol_at_T_shares`: sum of trade `size` values (share
                # quantity) up to T. The trade-API `size` field is a share
                # count, not USD notional, so the old v0.8 ledger field
                # `cumvol_at_T_usd` was mislabeled; downstream code that
                # used the old name should read `cumvol_at_T_shares` here
                # (or `cumvol_at_T_usd_notional` for the true USD-weighted
                # cumulative computed as sum of size * trade_price).
                "cumvol_at_T_shares": round(cumvol_shares, 2),
                "cumvol_at_T_usd_notional": round(cumvol_usd, 2),
                "leader_trailing_brier": round(leader_b, 6) if leader_b is not None else None,
                "random_pool_median_brier_at_T": round(rp_median, 6) if rp_median is not None else None,
                "leader_below_random_pool_median": leader_below_rp_median,
                "leader_is_skilled": skill_ground_truth.get(wallet),
            })
            followed_markets[mkey] += 1

        return self._compute_results()

    def _compute_results(self) -> dict:
        n = len(self.follow_trades)
        if n == 0:
            return {
                "params": self._params(),
                "n_follow_trades": 0,
                "total_pnl": 0.0,
                "mean_pnl": 0.0,
                "mean_return_pct": 0.0,
                "win_rate": None,
                "mean_brier": None,
                "mean_brier_filtered": None,
                "n_brier_filtered": 0,
                "price_source_breakdown": {},
                "fraction_above_random_pool_median_brier": None,
                "n_with_random_pool_compare": 0,
                "resolution_diagnostics": self.resolution_diagnostics,
                "trades": [],
            }
        total_pnl = sum(t["follower_pnl"] for t in self.follow_trades)
        mean_pnl = total_pnl / n
        total_invested = n * self.position_size
        wins = sum(1 for t in self.follow_trades if t["follower_pnl"] > 0)

        # mean_brier — average per-trade Brier across all follows
        briers = [t["trade_brier"] for t in self.follow_trades if "trade_brier" in t]
        mean_brier = sum(briers) / len(briers) if briers else None

        # mean_brier_filtered — restrict to:
        #   - market cumulative volume at T >= filter_min_volume_shares
        #     (historically the simulator stored a share-count cumulative
        #     under the misnamed field `cumvol_at_T_usd`; the threshold
        #     parameter name `filter_min_volume_usd` retains its API
        #     identifier for backward compatibility but now compares to
        #     `cumvol_at_T_shares`, which is what the simulator actually
        #     records).
        #   - fill_price (post-premium) <= filter_max_fill_price
        #   - price_source == "oracle_history" (not fallbacks; not leader-price proxy)
        eligible = [
            t for t in self.follow_trades
            if t.get("cumvol_at_T_shares", t.get("cumvol_at_T_usd", 0)) >= self.filter_min_volume_usd
            and t["follower_fill_price"] <= self.filter_max_fill_price
            and t.get("price_source") == "oracle_history"
        ]
        if eligible:
            mean_brier_filtered = sum(t["trade_brier"] for t in eligible) / len(eligible)
        else:
            mean_brier_filtered = None

        # price_source_breakdown — count by source
        breakdown: dict[str, int] = defaultdict(int)
        for t in self.follow_trades:
            breakdown[t.get("price_source", "unknown")] += 1

        # Random-pool diagnostic: of the trades for which we have a random-pool
        # median to compare against, what fraction had the leader's trailing
        # Brier strictly below it (i.e. the selection step picked a leader
        # better than the random-pool median)? Reported on the same name as
        # the synthetic-fixture diagnostic (fraction_above_random_pool_median_brier
        # is "fraction of follows where leader was BELOW (better than) the RP
        # median" — i.e., above-the-bar in skill).
        n_with_rp = sum(1 for t in self.follow_trades
                        if t.get("leader_below_random_pool_median") is not None)
        n_above_bar = sum(1 for t in self.follow_trades
                          if t.get("leader_below_random_pool_median") is True)
        fraction_above_rp_median = (
            round(n_above_bar / n_with_rp, 4) if n_with_rp > 0 else None
        )
        known_skill = [
            bool(t["leader_is_skilled"])
            for t in self.follow_trades
            if t.get("leader_is_skilled") is not None
        ]
        fraction_followed_skilled = (
            round(sum(known_skill) / len(known_skill), 4) if known_skill else None
        )

        return {
            "params": self._params(),
            "n_follow_trades": n,
            "total_invested": round(total_invested, 2),
            "total_pnl": round(total_pnl, 2),
            "mean_pnl": round(mean_pnl, 4),
            "mean_return_pct": round(100 * total_pnl / total_invested, 4),
            "win_rate": round(wins / n, 4),
            "mean_brier": round(mean_brier, 6) if mean_brier is not None else None,
            "mean_brier_filtered": (
                round(mean_brier_filtered, 6)
                if mean_brier_filtered is not None
                else None
            ),
            "n_brier_filtered": len(eligible),
            "price_source_breakdown": dict(breakdown),
            "fraction_above_random_pool_median_brier": fraction_above_rp_median,
            "n_with_random_pool_compare": n_with_rp,
            "fraction_followed_were_skilled": fraction_followed_skilled,
            "n_with_skill_ground_truth": len(known_skill),
            "resolution_diagnostics": self.resolution_diagnostics,
            "trades": self.follow_trades,
        }


# ── Entry point ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--traders_dir", type=str, required=True,
                        help="Directory of per-trader JSON files (e.g. data/traders_synthetic)")
    parser.add_argument("--out", type=str, default=None,
                        help="Output JSON path; default = metrics_v2/simulator_v2_<dirname>.json")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--lookback_days", type=int, default=90)
    parser.add_argument("--min_resolved", type=int, default=10)
    parser.add_argument("--warmup_days", type=int, default=90)
    parser.add_argument("--delta_seconds", type=int, default=3600)
    parser.add_argument("--bid_ask_premium", type=float, default=0.01)
    parser.add_argument("--position_size", type=float, default=100.0)
    parser.add_argument(
        "--follow_cap_scope",
        choices=["market_side", "leader_market_side"],
        default="market_side",
        help="Apply max_follow_per_market globally or separately per leader",
    )
    parser.add_argument(
        "--resolution_mode",
        choices=RESOLUTION_MODES,
        default="legacy_wallet_timestamp",
        help="Use the legacy wallet timestamp or a common condition-level map",
    )
    parser.add_argument(
        "--condition_resolution_map",
        help="JSON or JSON.GZ map required by --resolution_mode condition_map",
    )
    parser.add_argument("--leader_metric", type=str, default="brier",
                        choices=["brier", "win_rate", "pnl"],
                        help="Metric for leader scoring (default: brier)")
    parser.add_argument("--use_real_prices", action="store_true",
                        help="Use PriceHistoryClient (slow; only for real data, not yet wired)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                         format="%(asctime)s | %(levelname)s | %(message)s",
                         datefmt="%H:%M:%S")

    logger.info("Loading traders from %s", args.traders_dir)
    traders = load_traders(args.traders_dir)
    logger.info("Loaded %d traders", len(traders))
    condition_map = None
    if args.resolution_mode == "condition_map":
        if not args.condition_resolution_map:
            parser.error(
                "--condition_resolution_map is required with --resolution_mode condition_map"
            )
        if not args.use_real_prices:
            parser.error(
                "--use_real_prices is required with --resolution_mode condition_map"
            )
        condition_map = load_condition_resolution_map(args.condition_resolution_map)
        logger.info(
            "Loaded %d condition-resolution records from %s",
            len(condition_map["conditions"]),
            args.condition_resolution_map,
        )

    sim = SimulatorV2(
        k=args.k,
        lookback_days=args.lookback_days,
        min_resolved=args.min_resolved,
        warmup_days=args.warmup_days,
        delta_seconds=args.delta_seconds,
        bid_ask_premium=args.bid_ask_premium,
        position_size=args.position_size,
        follow_cap_scope=args.follow_cap_scope,
        resolution_mode=args.resolution_mode,
        leader_metric=args.leader_metric,
    )

    if args.use_real_prices:
        # PriceHistoryClient wiring. The final-outcome price fallback remains
        # available only in legacy wallet-timestamp mode.
        from price_history_client import PriceHistoryClient
        client = PriceHistoryClient()
        oracle = make_real_price_oracle(
            client,
            traders=traders if args.resolution_mode == "legacy_wallet_timestamp" else None,
            condition_resolution_map=condition_map,
            resolution_mode=args.resolution_mode,
        )
        logger.info("Running V2 simulator with real-data price oracle (params: %s)", sim._params())
        result = sim.run(
            traders,
            price_oracle=oracle,
            condition_resolution_map=condition_map,
        )
        # Emit cache + fallback statistics for monitoring
        logger.info("PriceHistoryClient stats: %s", client.stats())
        result["price_client_stats"] = client.stats()
    else:
        logger.info("Running V2 simulator with synthetic-proxy oracle (leader_price; params: %s)", sim._params())
        result = sim.run(
            traders,
            price_oracle=None,
            condition_resolution_map=condition_map,
        )

    logger.info("=" * 70)
    logger.info("Result summary:")
    logger.info("  follow trades:    %d", result["n_follow_trades"])
    if result["n_follow_trades"] > 0:
        logger.info("  total PnL:        $%.2f", result["total_pnl"])
        logger.info("  mean return:      %.4f%%", result["mean_return_pct"])
        logger.info("  win rate:         %.4f", result["win_rate"])
        if result.get("mean_brier") is not None:
            logger.info("  mean Brier:       %.6f", result["mean_brier"])
        if result.get("mean_brier_filtered") is not None:
            logger.info("  mean Brier (filt):%.6f  (n=%d)",
                        result["mean_brier_filtered"], result["n_brier_filtered"])
        if result.get("price_source_breakdown"):
            logger.info("  price source breakdown: %s", result["price_source_breakdown"])
    logger.info("=" * 70)

    out_path = args.out
    if out_path is None:
        os.makedirs(os.path.join(os.path.dirname(__file__), "..", "..", "metrics_v2"), exist_ok=True)
        dir_label = os.path.basename(os.path.normpath(args.traders_dir))
        out_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "metrics_v2",
            f"simulator_v2_{dir_label}.json"
        )

    # Persist a summary (without the per-trade ledger to keep it small)
    summary = {k: v for k, v in result.items() if k != "trades"}
    summary["n_trades_in_ledger"] = len(result.get("trades", []))
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    logger.info("Saved summary to %s", out_path)


if __name__ == "__main__":
    main()
