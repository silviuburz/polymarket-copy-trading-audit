"""Strict read-only source simulation shared by all declared expansion grids."""
from __future__ import annotations

import bisect
import gzip
import json
import logging
import math
import sqlite3
import statistics
import sys
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import requests
from scipy.stats import binomtest, t as student_t

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from analysis.studies.d1_rebuild.methods_expansion_common import (
    atomic_json, canonical_hash, readonly, sha256_file, write_gzip,
    require_disk,
)
from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_writer

logger = logging.getLogger("methods_simulation")
DAY = 86400
ENGINE_SHA256 = sha256_file(Path(__file__))


@dataclass(frozen=True)
class Selection:
    metric: str = "brier"
    lookback: int = 90
    minimum: int = 10
    top_k: int = 10
    recent: bool = False


@dataclass(frozen=True)
class Execution:
    delay: int = 3600
    gate: str = "G0_ungated"
    cap_scope: str = "none"
    first_m: int | None = None
    horizon_days: int | None = None
    secondary_history: bool = False


def mean_interval(values: list[float], units: list[int]) -> dict:
    if len(values) != len(units):
        raise ValueError("values and grouping units differ in length")
    if not values:
        return {"n": 0, "leaders": 0, "mean_pct": None, "ci95": [None, None],
                "interval_status": "empty_sample"}
    average = statistics.fmean(values)
    sums = defaultdict(float)
    for value, unit in zip(values, units, strict=True):
        sums[unit] += value - average
    count = len(sums)
    if count < 2:
        return {"n": len(values), "leaders": count, "mean_pct": average,
                "ci95": [None, None], "interval_status": "fewer_than_two_leaders"}
    variance = count / (count - 1) * sum(value * value for value in sums.values()) / len(values) ** 2
    half = float(student_t.ppf(.975, count - 1)) * math.sqrt(variance)
    return {"n": len(values), "leaders": count, "mean_pct": average,
            "ci95": [average - half, average + half],
            "interval_status": "nominal_independent_leader_working_interval"}


def return_summary(rows: list[dict], field="return_pct") -> dict:
    values = [row[field] for row in rows]
    units = [row["unit"] for row in rows]
    result = mean_interval(values, units)
    groups = defaultdict(list)
    for row in rows:
        groups[row["unit"]].append(row[field])
    if not groups:
        return {**result, "top_1_share": None, "top_2_share": None, "effective_hhi": None,
                "effective_entropy": None, "equal_leader": mean_interval([], []),
                "drop_top_two": mean_interval([], []), "leader_sign_test_p": None}
    sizes = sorted(((len(items), unit) for unit, items in groups.items()), key=lambda pair: (-pair[0], pair[1]))
    shares = [size / len(rows) for size, _ in sizes]
    means = [statistics.fmean(items) for _, items in sorted(groups.items())]
    equal = mean_interval(means, list(range(len(means))))
    if len(means) > 1:
        se = statistics.stdev(means) / math.sqrt(len(means))
        half = float(student_t.ppf(.975, len(means) - 1)) * se
        equal["ci95"] = [statistics.fmean(means) - half, statistics.fmean(means) + half]
    top = {unit for _, unit in sizes[:2]}
    trimmed = [row for row in rows if row["unit"] not in top]
    positive = sum(mean > 0 for mean in means)
    negative = sum(mean < 0 for mean in means)
    result.update({
        "top_1_share": shares[0], "top_2_share": sum(shares[:2]),
        "effective_hhi": 1 / sum(share ** 2 for share in shares),
        "effective_entropy": math.exp(-sum(share * math.log(share) for share in shares)),
        "equal_leader": equal,
        "drop_top_two": mean_interval([row[field] for row in trimmed], [row["unit"] for row in trimmed]),
        "positive_leaders": positive, "negative_leaders": negative,
        "leader_sign_test_p": float(binomtest(positive, positive + negative, .5).pvalue) if positive + negative else None,
    })
    return result


def price_gate(name: str, mid: float, leader: float, premium=.01) -> bool:
    if name == "G0_ungated":
        return True
    if name == "G1_fill_le_leader":
        return mid + premium <= leader
    if name == "G2_mid_le_leader":
        return mid <= leader
    if name == "G3_drift_le_2c":
        return mid <= leader + .02
    if name == "G4_drift_le_5c":
        return mid <= leader + .05
    if name == "G5_flat_band":
        return abs(mid - leader) <= .005
    raise ValueError(f"unknown price gate: {name}")


def days_between(start: int, end: int) -> list[int]:
    return list(range(start // DAY, end // DAY + 1))


class Context:
    def __init__(self, source: Path, economics: Path, directory: Path, arm: str, *, clock_overlay: Path,
                 entity_exclusions: Path | None = None):
        self.source, self.economics, self.directory, self.arm = source, economics, directory, arm
        self.clock_overlay = json.loads(clock_overlay.read_text(encoding="utf-8"))
        self.clock_overlay_digest = sha256_file(clock_overlay)
        self.excluded_entities = (
            json.loads(entity_exclusions.read_text(encoding="utf-8"))["excluded_wallets"]
            if entity_exclusions is not None else {}
        )
        self.entity_digest = sha256_file(entity_exclusions) if entity_exclusions is not None else None
        self.economic_digest = sha256_file(economics)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "simulation_context.sqlite"
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE IF NOT EXISTS trades(
                event_id INTEGER PRIMARY KEY,unit INTEGER,ts INTEGER,day INTEGER,asset TEXT,
                condition_id TEXT,label TEXT,side TEXT,leader_price REAL,size REAL,
                resolution_status INTEGER,resolution_ts INTEGER,payout REAL,clock_source TEXT);
            CREATE TABLE IF NOT EXISTS slots(
                plan_id TEXT,day INTEGER,unit INTEGER,rank_ts INTEGER,score_count INTEGER,
                buy_count INTEGER,spell INTEGER,spell_start INTEGER,trailing_buys INTEGER,
                PRIMARY KEY(plan_id,day,unit));
            CREATE TABLE IF NOT EXISTS score_facts(
                resolution_id INTEGER PRIMARY KEY,unit INTEGER,ts INTEGER,brier REAL,
                won REAL,legacy_roi REAL,pnl REAL,cost REAL);
        """)
        self.wallets = {}
        self.times = None
        self.score_columns = {}
        self.buy_times = {}
        self.cached_selections = OrderedDict()
        self.feature_cache = OrderedDict()
        self._prepare()

    def _prepare(self):
        with readonly(self.source) as source:
            metadata = dict(source.execute("SELECT key,value FROM metadata"))
            self.start, self.end = int(metadata["start_ts"]), int(metadata["end_ts"])
            self.score_start = int(metadata["score_since_ts"])
            source_wallets = dict(source.execute("SELECT wallet_id,wallet FROM source_wallets WHERE complete=1"))
            self.excluded_units = {unit for unit, wallet in source_wallets.items() if wallet in self.excluded_entities}
            self.wallets = {
                unit: wallet for unit, wallet in source_wallets.items()
                if wallet not in self.excluded_entities
            }
            recorded = self.db.execute("SELECT value FROM metadata WHERE key='source_sha256'").fetchone()
            source_digest = sha256_file(self.source)
            self.source_digest = source_digest
            if recorded and recorded[0] != source_digest:
                raise ValueError("simulation context source changed")
            recorded_econ = self.db.execute("SELECT value FROM metadata WHERE key='economics_sha256'").fetchone()
            if recorded_econ and recorded_econ[0] != self.economic_digest:
                raise ValueError("simulation context economic inputs changed")
            if not recorded_econ:
                self.db.execute("INSERT INTO metadata VALUES ('economics_sha256',?)", (self.economic_digest,))
                self.db.commit()
            if not recorded:
                logger.info("%s preparing indexed read-only source projection", self.arm)
                last = self.db.execute("SELECT COALESCE(MAX(event_id),0) FROM trades").fetchone()[0]
                cursor = source.execute("""
                    SELECT t.event_id,t.wallet_id,t.ts,CAST(t.ts/86400 AS INTEGER),t.asset,
                           t.condition_id,t.outcome_side,t.side,t.leader_price,t.leader_size,
                           t.resolution_status,t.resolution_ts,t.outcome,t.clock_source
                    FROM trade_events t JOIN source_wallets w USING(wallet_id)
                    WHERE w.complete=1 AND t.event_id>? ORDER BY t.event_id
                """, (last,))
                while True:
                    batch = cursor.fetchmany(20000)
                    if not batch:
                        break
                    self.db.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
                    self.db.commit()
                self.db.executescript("""
                    CREATE INDEX IF NOT EXISTS trades_unit_day ON trades(unit,day,ts,event_id);
                    CREATE INDEX IF NOT EXISTS trades_day ON trades(day,ts,event_id);
                    CREATE INDEX IF NOT EXISTS slots_plan ON slots(plan_id,day,unit);
                """)
                self.db.execute("INSERT INTO metadata VALUES ('source_sha256',?)", (source_digest,))
                self.db.commit()
            if self.excluded_units:
                placeholders = ",".join("?" for _ in self.excluded_units)
                self.day_times = dict(self.db.execute(
                    f"SELECT day,MIN(ts) FROM trades WHERE unit NOT IN ({placeholders}) GROUP BY day",
                    sorted(self.excluded_units)))
            else:
                self.day_times = dict(self.db.execute("SELECT day,MIN(ts) FROM trades GROUP BY day"))
            self.days = days_between(self.start, self.end)
            self.times = np.array([self.day_times.get(day, day * DAY) for day in self.days], dtype=np.int64)
            source.execute("ATTACH DATABASE ? AS economics", (self.economics.resolve().as_uri() + "?mode=ro",))
            score_ready = self.db.execute("SELECT value FROM metadata WHERE key='score_facts_ready'").fetchone()
            if not score_ready:
                last = self.db.execute("SELECT COALESCE(MAX(resolution_id),0) FROM score_facts").fetchone()[0]
                cursor = source.execute("""
                    SELECT r.resolution_id,r.wallet_id,r.resolution_ts,r.brier,r.won,
                           r.return_per_dollar,e.pnl_usdc,e.purchase_cost_proxy
                    FROM resolution_events r JOIN source_wallets w USING(wallet_id)
                    LEFT JOIN economics.score_economics e USING(resolution_id)
                    WHERE w.complete=1 AND r.resolution_id>? ORDER BY r.resolution_id
                """, (last,))
                while True:
                    batch = cursor.fetchmany(20000)
                    if not batch:
                        break
                    self.db.executemany("INSERT INTO score_facts VALUES (?,?,?,?,?,?,?,?)", batch)
                    self.db.commit()
                self.db.execute("CREATE INDEX IF NOT EXISTS score_unit_ts ON score_facts(unit,ts,resolution_id)")
                self.db.execute("INSERT INTO metadata VALUES ('score_facts_ready','1')")
                self.db.commit()
            clock_ready = self.db.execute("SELECT value FROM metadata WHERE key='clock_overlay_sha256'").fetchone()
            if clock_ready and clock_ready[0] != self.clock_overlay_digest:
                raise ValueError("clock reconciliation changed; preserve the old context and create a new one")
            if not clock_ready:
                self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS strict_condition_overrides(
                        condition_id TEXT PRIMARY KEY,resolution_ts INTEGER,clock_source TEXT,usable INTEGER);
                    CREATE TABLE IF NOT EXISTS strict_score_overrides(
                        resolution_id INTEGER PRIMARY KEY,corrected_ts INTEGER,usable INTEGER);
                """)
                self.db.execute("DELETE FROM strict_condition_overrides")
                self.db.execute("DELETE FROM strict_score_overrides")
                self.db.executemany("INSERT INTO strict_condition_overrides VALUES (?,?,?,?)", [
                    (condition, row["resolution_ts"], row["clock_source"], int(row["usable"]))
                    for condition, row in self.clock_overlay["conditions"].items()
                ])
                scoring_arm = "historical" if self.arm == "historical" else "prospective"
                for row in self.clock_overlay["score_rows"][scoring_arm]:
                    original = self.db.execute(
                        "SELECT unit,ts FROM score_facts WHERE resolution_id=?", (row["resolution_id"],),
                    ).fetchone()
                    if original != (row["unit"], row["original_ts"]):
                        raise ValueError("clock correction does not match the original score row")
                self.db.executemany("INSERT INTO strict_score_overrides VALUES (?,?,?)", [
                    (row["resolution_id"], row["corrected_ts"], int(row["usable"]))
                    for row in self.clock_overlay["score_rows"][scoring_arm]
                ])
                self.db.execute("""UPDATE trades SET
                    resolution_ts=(SELECT resolution_ts FROM strict_condition_overrides c WHERE c.condition_id=trades.condition_id),
                    resolution_status=CASE WHEN (SELECT usable FROM strict_condition_overrides c
                        WHERE c.condition_id=trades.condition_id)=1 THEN resolution_status ELSE 1 END,
                    clock_source=(SELECT clock_source FROM strict_condition_overrides c
                        WHERE c.condition_id=trades.condition_id),
                    payout=CASE WHEN (SELECT usable FROM strict_condition_overrides c
                        WHERE c.condition_id=trades.condition_id)=1 THEN payout ELSE NULL END
                    WHERE condition_id IN (SELECT condition_id FROM strict_condition_overrides)""")
                self.db.execute("""UPDATE score_facts SET ts=(SELECT corrected_ts FROM strict_score_overrides s
                    WHERE s.resolution_id=score_facts.resolution_id)
                    WHERE resolution_id IN (SELECT resolution_id FROM strict_score_overrides WHERE usable=1)""")
                self.db.execute("""DELETE FROM score_facts WHERE resolution_id IN
                    (SELECT resolution_id FROM strict_score_overrides WHERE usable=0)""")
                unknown = self.db.execute("""SELECT COUNT(*) FROM trades WHERE resolution_status=3
                    AND (clock_source IS NULL OR clock_source<>'polygon_condition_resolution')""").fetchone()[0]
                if unknown:
                    raise ValueError("unreconciled non-Polygon trade clocks remain")
                self.db.execute("INSERT INTO metadata VALUES ('clock_overlay_sha256',?)", (self.clock_overlay_digest,))
                self.db.commit()
            for index, (unit, wallet) in enumerate(sorted(self.wallets.items()), 1):
                rows = self.db.execute("""
                    SELECT ts,brier,won,legacy_roi,pnl,cost
                    FROM score_facts WHERE unit=? ORDER BY ts,resolution_id
                """, (unit,)).fetchall()
                array = np.array([[row[0], row[1], row[2], row[3],
                                   row[4] if row[4] is not None else np.nan,
                                   row[5] if row[5] is not None else np.nan] for row in rows], dtype=float)
                if not rows:
                    array = np.empty((0, 6), dtype=float)
                self.score_columns[unit] = array
                self.buy_times[unit] = np.array([row[0] for row in self.db.execute(
                    "SELECT ts FROM trades WHERE unit=? AND side='BUY' ORDER BY ts,event_id", (unit,),
                )], dtype=np.int64)
                if index % 250 == 0:
                    logger.info("%s score-series loaded wallets=%d/%d", self.arm, index, len(self.wallets))

    def select(self, config: Selection) -> tuple[str, dict]:
        identity = canonical_hash({"config": asdict(config), "engine_sha256": ENGINE_SHA256})[:20]
        if identity in self.cached_selections:
            return identity, self.cached_selections[identity]
        evidence = self.directory / f"selection_{identity}.json.gz"
        if evidence.exists():
            with gzip.open(evidence, "rt", encoding="utf-8") as handle:
                summary = json.load(handle)
            self.cached_selections[identity] = summary
            while len(self.cached_selections) > 4:
                self.cached_selections.popitem(last=False)
            return identity, summary
        feature_key = config.metric, config.lookback
        if feature_key in self.feature_cache:
            unfiltered = self.feature_cache[feature_key]
        else:
            unfiltered = self._features(config.metric, config.lookback)
            self.feature_cache[feature_key] = unfiltered
            while len(self.feature_cache) > 2:
                self.feature_cache.popitem(last=False)
        by_day = [
            [row for row in rows if row[3] >= config.minimum and (not config.recent or row[4] >= 5)]
            for rows in unfiltered
        ]
        eligible_counts = [len(rows) for rows in by_day]
        chosen = []
        prior = {}
        spell_counts = Counter()
        for i, candidates in enumerate(by_day):
            today = set()
            for _, _, unit, count, buys, trailing_buys in sorted(candidates)[:config.top_k]:
                today.add(unit)
                if unit not in prior:
                    spell_counts[unit] += 1
                    start = int(self.times[i])
                else:
                    start = prior[unit]
                chosen.append({
                    "day": self.days[i], "unit": unit, "rank_ts": int(self.times[i]),
                    "score_count": count, "buy_count": buys, "spell": spell_counts[unit],
                    "spell_start": start,
                    "trailing_buys": trailing_buys,
                })
            prior = {row["unit"]: row["spell_start"] for row in chosen[-len(today):]} if today else {}
        self.db.executemany("INSERT OR REPLACE INTO slots VALUES (?,?,?,?,?,?,?,?,?)", [
            (identity, row["day"], row["unit"], row["rank_ts"], row["score_count"],
             row["buy_count"], row["spell"], row["spell_start"], row["trailing_buys"]) for row in chosen
        ])
        self.db.commit()
        summary = {
            "config": asdict(config), "days": self.days, "eligible_counts": eligible_counts,
            "slots": chosen,
            "left_truncated_lookback_days": int(sum(self.times - config.lookback * DAY < self.score_start)),
            "source_sha256": self.source_digest,
            "clock_overlay_sha256": self.clock_overlay_digest,
            "entity_exclusions_sha256": self.entity_digest,
            "trade_history_start_ts": self.start,
        }
        write_gzip(evidence, summary)
        self.cached_selections[identity] = summary
        while len(self.cached_selections) > 4:
            self.cached_selections.popitem(last=False)
        return identity, summary

    def _features(self, metric: str, lookback: int) -> list:
        by_day = [[] for _ in self.days]
        for unit, array in self.score_columns.items():
            clocks = array[:, 0]
            left = np.searchsorted(clocks, self.times - lookback * DAY, side="left")
            right = np.searchsorted(clocks, self.times, side="left")
            buys = self.buy_times[unit]
            recent_buy = np.searchsorted(buys, self.times, side="left") - np.searchsorted(buys, self.times - 14 * DAY, side="left")
            trailing_buy = np.searchsorted(buys, self.times, side="left") - np.searchsorted(buys, self.times - lookback * DAY, side="left")
            for i, (start, stop) in enumerate(zip(left, right, strict=True)):
                rows = array[start:stop]
                if metric in ("total_pnl", "stake_roi"):
                    valid = np.isfinite(rows[:, 4])
                    if metric == "stake_roi":
                        valid &= np.isfinite(rows[:, 5]) & (rows[:, 5] > 0)
                    rows = rows[valid]
                count = len(rows)
                if not count:
                    continue
                if metric == "brier":
                    score = sum(rows[:, 1].tolist()) / count
                elif metric == "win_rate":
                    score = -float(np.mean(rows[:, 2]))
                elif metric == "equal_pos_roi":
                    score = -float(np.mean(rows[:, 3]))
                elif metric == "total_pnl":
                    score = -float(np.sum(rows[:, 4]))
                elif metric == "stake_roi":
                    score = -float(np.sum(rows[:, 4]) / np.sum(rows[:, 5]))
                else:
                    raise ValueError(metric)
                by_day[i].append((score, self.wallets[unit], unit, count,
                                  int(recent_buy[i]), int(trailing_buy[i])))
        return by_day

    def candidates(self, identity: str, start: int, end: int):
        cursor = self.db.execute("""
            SELECT t.*,s.rank_ts,s.score_count,s.buy_count,s.spell,s.spell_start,s.trailing_buys
            FROM slots s JOIN trades t ON t.unit=s.unit AND t.day=s.day
            WHERE s.plan_id=? AND t.ts>=s.rank_ts AND t.ts BETWEEN ? AND ? AND t.side='BUY'
            ORDER BY t.ts,t.event_id
        """, (identity, start, end))
        for row in cursor:
            yield {
                "event_id": row[0], "unit": row[1], "action_ts": row[2], "day": row[3],
                "asset": row[4], "conditionId": row[5], "label": row[6], "side": row[7],
                "leader_price": row[8], "leader_size": row[9], "resolution_status": row[10],
                "resolution_ts": row[11], "payout": row[12], "clock_source": row[13],
                "rank_ts": row[14], "score_count": row[15], "prior_buys": row[16],
                "spell": row[17], "spell_start": row[18],
                "trailing_buys": row[19],
            }


def summary_cells(accepted: list[dict]) -> dict:
    direct = [row for row in accepted if row["source"] == "history"]
    interior = [row for row in direct if .01 <= row["mid"] <= .99]
    return {
        "raw_accepted": len(accepted),
        "price_sources": dict(Counter(row["source"] for row in accepted)),
        "full_support": return_summary(direct), "interior": return_summary(interior),
        "all_recorded_sources": return_summary(accepted),
        "observation_lag": {
            "median_seconds": statistics.median(row["observation_ts"] - row["target_ts"] for row in direct) if direct else None,
            "maximum_seconds": max((row["observation_ts"] - row["target_ts"] for row in direct), default=None),
        },
    }


def selection_funnel(summary: dict, candidates: Iterable[dict], accepted: list[dict], start: int, end: int) -> dict:
    slots = [slot for slot in summary["slots"] if start // DAY <= slot["day"] <= end // DAY]
    selected = {row["unit"] for row in slots}
    active, active_slots, counts = set(), set(), Counter()
    for row in candidates:
        active.add(row["unit"])
        active_slots.add((row["day"], row["unit"]))
        counts[row["unit"]] += 1
    accepted_units = {row["unit"] for row in accepted if row["source"] == "history"}
    forward = [counts[unit] for unit in selected]
    daily = [count for day, count in zip(summary["days"], summary["eligible_counts"], strict=True)
             if start // DAY <= day <= end // DAY]
    return {
        "mean_daily_eligible_wallets": statistics.fmean(daily) if daily else None,
        "distinct_selected_leaders": len(selected), "selected_leader_days": len(slots),
        "selection_window_activity": {
            "mean_resolved_positions": statistics.fmean(row["score_count"] for row in slots) if slots else None,
            "median_resolved_positions": statistics.median(row["score_count"] for row in slots) if slots else None,
            "mean_prior_14d_buys": statistics.fmean(row["buy_count"] for row in slots) if slots else None,
            "median_prior_14d_buys": statistics.median(row["buy_count"] for row in slots) if slots else None,
            "mean_trailing_lookback_buys": statistics.fmean(row["trailing_buys"] for row in slots) if slots else None,
            "median_trailing_lookback_buys": statistics.median(row["trailing_buys"] for row in slots) if slots else None,
        },
        "forward_activity_survival": {
            "pct_selected_leaders_with_any_forward_buy": 100 * len(active) / len(selected) if selected else None,
            "pct_selected_leader_days_with_buy": 100 * len(active_slots) / len(slots) if slots else None,
            "pct_selected_leaders_with_accepted_follow": 100 * len(accepted_units) / len(selected) if selected else None,
            "mean_forward_candidate_buys_per_selected_leader": statistics.fmean(forward) if forward else None,
            "median_forward_candidate_buys_per_selected_leader": statistics.median(forward) if forward else None,
        },
        "left_truncated_lookback_days_in_arm": summary["left_truncated_lookback_days"],
        "selected_slots_with_left_truncated_14d_buy_history": sum(
            slot["rank_ts"] - 14 * DAY < summary["trade_history_start_ts"] for slot in slots),
        "selected_slots_with_left_truncated_buy_lookback": sum(
            slot["rank_ts"] - summary["config"]["lookback"] * DAY < summary["trade_history_start_ts"]
            for slot in slots),
        "buy_counts_use_captured_tape_only": True,
        "score_count_definition": "Rows with an observed value for the chosen metric; missing economic fields are not zero.",
        "accepted_is_public_quote_stub_not_proven_executable": True,
    }


def simulate(context: Context, selection: Selection, execution: Execution, quote,
             start: int, end: int, *, evidence_dir: Path, carry_from: int | None = None,
             frozen_quotes: dict | None = None, quote_producer_sha256: str | None = None,
             quote_dependency_sha256: str | None = None) -> dict:
    identity, selection_summary = context.select(selection)
    case = {"selection": asdict(selection), "execution": asdict(execution),
            "start": start, "end": end, "carry_from": carry_from, "arm": context.arm,
            "engine_sha256": ENGINE_SHA256, "quote_producer_sha256": quote_producer_sha256,
            "quote_dependency_sha256": quote_dependency_sha256,
            "clock_overlay_sha256": context.clock_overlay_digest,
            "entity_exclusions_sha256": context.entity_digest,
            "source_store_sha256": context.source_digest, "economic_inputs_sha256": context.economic_digest}
    case_id = canonical_hash(case)[:24]
    evidence_path = evidence_dir / f"{case_id}.json.gz"
    result_path = evidence_dir / f"{case_id}.summary.json"
    if result_path.exists():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if result["evidence_sha256"] != sha256_file(evidence_path):
            raise ValueError("simulation checkpoint evidence differs")
        return result
    require_disk(evidence_dir.parent)
    followed, accepted = set(), []
    lifetime_counts, spell_counts = Counter(), Counter()
    diagnostics = Counter()
    uncertain_keys, uncertain_units, uncertain_spells = set(), set(), set()
    record_count = settlement_proximity = 0
    header = {"case": case, "selection_id": identity,
              "format": "candidate_records_json_lines_array_v1",
              "scope": "Derived minimal simulation evidence; source data and quote cache required for raw reconstruction."}
    with candidate_writer(evidence_path, header) as append:
        for index, candidate in enumerate(context.candidates(identity, carry_from if carry_from is not None else start, end), 1):
            row = dict(candidate)
            in_window = row["action_ts"] >= start
            key = row["unit"], row["conditionId"], row["label"]
            spell_key = row["unit"], row["spell"]
            target = row["action_ts"] + execution.delay
            row["target_ts"] = target
            status = None
            if key in followed:
                status = "cap_suppressed"
            elif execution.cap_scope == "spell" and execution.first_m is not None and spell_counts[spell_key] >= execution.first_m:
                status = "spell_first_m_exhausted"
            elif execution.cap_scope == "lifetime" and execution.first_m is not None and lifetime_counts[row["unit"]] >= execution.first_m:
                status = "lifetime_first_m_exhausted"
            elif execution.horizon_days is not None and row["action_ts"] >= row["spell_start"] + execution.horizon_days * DAY:
                status = "spell_time_horizon_exhausted"
            elif row["resolution_status"] != 3 or row["resolution_ts"] is None or row["payout"] not in (0.0, 1.0):
                status = f"missing_common_condition_status_{row['resolution_status']}"
            elif not row["rank_ts"] <= row["action_ts"] < target:
                status = "invalid_action_delay_order"
            elif target >= row["resolution_ts"]:
                status = "settlement_proximity"
            else:
                lookup_key = (row["action_ts"], context.wallets[row["unit"]].lower(), row["conditionId"], row["label"])
                try:
                    observation = frozen_quotes.get(lookup_key) if frozen_quotes and execution.delay == 3600 else None
                    if observation is None:
                        observation = quote(row["asset"], target, condition_id=row["conditionId"])
                except (requests.RequestException, RuntimeError, ValueError, OSError) as error:
                    logger.error("Quote evidence unavailable arm=%s event=%d error=%s", context.arm, row["event_id"], error)
                    status = "quote_request_unavailable"
                    row["quote_error"] = f"{type(error).__name__}: {error}"
                    observation = None
                if status is None:
                    if observation is None:
                        status = "no_quote_in_archived_or_captured_search"
                    else:
                        timestamp, mid = observation.get("t"), observation.get("p")
                        if (type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                                or int(timestamp) != timestamp):
                            status = "invalid_quote_timestamp"
                        elif not target <= int(timestamp) < row["resolution_ts"]:
                            status = "no_quote_before_common_settlement"
                        elif not isinstance(mid, (int, float)) or not math.isfinite(mid) or not 0 <= mid <= 1:
                            status = "invalid_quote_price"
                        elif mid + .01 > 1:
                            status = "fill_out_of_bounds"
                        elif not price_gate(execution.gate, mid, row["leader_price"]):
                            status = "price_movement_gate_rejected"
                        elif ((execution.cap_scope == "lifetime" and execution.first_m is not None
                               and row["unit"] in uncertain_units)
                              or (execution.cap_scope == "spell" and execution.first_m is not None
                                  and spell_key in uncertain_spells)):
                            status = "unknown_prior_horizon_state"
                        elif key in uncertain_keys:
                            status = "unknown_prior_follow_cap"
                            if execution.first_m is None and execution.horizon_days is None:
                                followed.add(key)
                        else:
                            status = "accepted"
                            row.update({
                                "observation_ts": int(timestamp), "mid": mid, "fill": mid + .01,
                                "source": observation["source"],
                                "quote_provenance": observation,
                                "return_pct": round(100 * (row["payout"] / (mid + .01) - 1), 4),
                                "leader_return_pct": 100 * (row["payout"] / row["leader_price"] - 1) if row["leader_price"] > 0 else None,
                            })
                            lifetime_counts[row["unit"]] += 1
                            spell_counts[spell_key] += 1
                            row["lifetime_follow_index"] = lifetime_counts[row["unit"]]
                            row["spell_follow_index"] = spell_counts[spell_key]
                            followed.add(key)
                            if in_window:
                                accepted.append(row)
            if status == "quote_request_unavailable":
                uncertain_keys.add(key)
                uncertain_units.add(row["unit"])
                uncertain_spells.add(spell_key)
            if in_window:
                row["first_exit"] = status
                append(row)
                record_count += 1
                settlement_proximity += int(
                    row["resolution_ts"] is not None and row["target_ts"] >= row["resolution_ts"])
                diagnostics[status] += 1
            if index % 10000 == 0:
                logger.info("%s case=%s candidates=%d accepted=%d", context.arm, case_id, index, len(accepted))
    if sum(diagnostics.values()) != record_count or len(accepted) != diagnostics["accepted"]:
        raise ValueError("candidate first-exit accounting failed")
    result = {
        "case_id": case_id, **case, "candidate_count": record_count,
        "first_exit": dict(diagnostics), **summary_cells(accepted),
        "selection_funnel": selection_funnel(
            selection_summary, context.candidates(identity, start, end), accepted, start, end),
        "policy_coverage_complete": not any(diagnostics[value] for value in (
            "quote_request_unavailable", "unknown_prior_follow_cap", "unknown_prior_horizon_state")),
        "candidate_settlement_proximity_before_cap": settlement_proximity,
        "uncertainty_scope": "Unknown earlier acceptance is propagated through follow/horizon cap states; reported means use definitely accepted quoted events.",
        "evidence_file": evidence_path.name, "evidence_sha256": sha256_file(evidence_path),
    }
    atomic_json(result_path, result)
    logger.info("%s case completed=%s candidates=%d direct=%d",
                context.arm, case_id, record_count, result["full_support"]["n"])
    return result
