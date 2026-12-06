"""Recompute the FRL revision outputs that rest on ranking inputs, from fact files alone.

Shared by the offline runner (tools/reproduce_frl_r1.py) and by the exporter's self-checks
(tools/export_frl_r1_facts.py), so that both run the same code. Every function takes
``resolve(name) -> Path`` for file names relative to the data bundle root.

* ``capture_result``: the capture check (frl_r1_ranking_timing, pre-specification Section 5.2).
* ``v1v2_results``: the v1 and v2 record comparison (frl_r1_v1_v2_compare keys and bands, Section 6.2).
* ``replay_rerun``: the published Brier case on another score table (reruns of Sections 5.1 and 6.2),
  through the public fact replay of the first release (FactsContext, FrozenQuotes).
* ``replay_midrange_arm``: the midrange-only Brier rule (Section 7; Table 4 row), on the first-release
  facts with the average price of each score row and the extra candidate trades and quotes.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from reproduce_copy_trading import invalid, json_lines, read_json  # noqa: E402

ARM_OF_RERUN = "prospective60"


def column_list(array) -> list:
    """A column from duckdb fetchnumpy as a list, with SQL NULL as None."""
    import numpy as np
    if isinstance(array, np.ma.MaskedArray):
        return [None if masked else value
                for value, masked in zip(array.data.tolist(), np.ma.getmaskarray(array).tolist())]
    return array.tolist()


def parquet(path: Path) -> dict:
    import duckdb
    con = duckdb.connect()
    con.execute("SET preserve_insertion_order = true")
    return con.execute("SELECT * FROM read_parquet(?)", [str(path)]).fetchnumpy()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------------------- capture check

def capture_result(resolve, folder: str = "captures") -> dict:
    """frl_r1_capture_check.json (the logic of frl_r1_ranking_timing.run_captures after loading)."""
    import numpy as np
    from analysis.studies.d1_rebuild import frl_r1_ranking_timing as rt

    times = read_json(resolve(f"{folder}/ranking_times.json"))["ranking_times"]
    table = parquet(resolve(f"{folder}/scoring_rows.parquet"))
    stamps, units = table["resolution_ts"], table["unit"]
    brier_rows = list(zip(stamps.tolist(), units.tolist(), table["brier"].tolist()))
    inside = (stamps >= times[0] - rt.LOOKBACK) & (stamps < times[-1])
    order = np.argsort(stamps[inside], kind="stable")
    scored = {"key": table["position_key"][inside][order], "wallet": units[inside][order].astype(np.int32),
              "resolution_ts": stamps[inside][order], "price": table["average_price"][inside][order]}
    selected = rt.top_ten(brier_rows, times)
    del brier_rows
    captured = defaultdict(list)
    rows = parquet(resolve(f"{folder}/captured_prices.parquet"))
    for key, captured_at, price in zip(rows["position_key"].tolist(), rows["captured_at"].tolist(),
                                       rows["avg_price"].tolist()):
        captured[key].append((captured_at, price))
    archives = read_json(resolve(f"{folder}/archives.json"))["archives"]
    wanted = set(scored["key"].tolist())
    return {"prespecification_commit": rt.PRESPEC_COMMIT, "section": "5.2", "created_utc": now(),
            "archives": archives, "ranking_times": len(times), "scored_positions": int(len(scored["key"])),
            "positions_in_any_capture": sum(key in captured for key in wanted), "tolerance": rt.TOLERANCE,
            "all_wallets": rt.compare(scored, captured, times),
            "published_top_ten": rt.compare(scored, captured, times, selected),
            "top_ten_distinct_wallets": len(set().union(*selected))}


# ---------------------------------------------------------------------------- v1 and v2 records

def v1v2_results(resolve, folder: str = "v1_v2") -> tuple[dict, dict]:
    """frl_r1_v1_v2_keys.json (without positions_all) and frl_r1_v1_v2_bands.json."""
    import numpy as np
    from analysis.studies.d1_rebuild import frl_r1_v1_v2_compare as vc

    document = read_json(resolve(f"{folder}/wallets.json"))
    table = parquet(resolve(f"{folder}/scored_positions.parquet"))
    wallet_of = table["wallet_index"].astype(np.int64)
    if len(wallet_of) and bool(np.any(np.diff(wallet_of) < 0)):
        invalid("scored positions must be ordered by wallet index")

    def rows(label, low, high):
        values = {name: column_list(table[f"{label}_{name}"][low:high])
                  for name in ("present", "avg_price", "total_bought", "realized_pnl", "outcome", "payout")}
        status = column_list(table["v2_status"][low:high])
        return [{"conditionId": f"c{low + i}", "asset": "a", "avgPrice": values["avg_price"][i],
                 "totalBought": values["total_bought"][i], "realizedPnl": values["realized_pnl"][i],
                 "outcome": values["outcome"][i], "status": status[i] if label == "v2" else None,
                 "payout": values["payout"][i]}
                for i in range(high - low) if values["present"][i]]

    trades, scored, per_wallet = Counter(), Counter(), []
    groups = {name: {"wallets": 0, "bands": Counter(), "v1_only": Counter(), "v2_only": Counter(),
                     "both_v2_rows": Counter()} for name in ("complete", "incomplete")}
    payout_of = lambda row: row["payout"]
    for entry in document["wallets"]:
        if entry["v1_keys_sha256"] != entry["v2_keys_sha256"]:
            invalid(f"wallet {entry['index']}: trade keys differ; this check needs the per-key facts")
        n = entry["v1_buy_keys"]
        t = Counter(v1=n, v2=entry["v2_buy_keys"], both=n, v1_only=0, v2_only=0,
                    v1_only_near_match_in_v2=0, v2_only_near_match_in_v1=0)
        low = int(np.searchsorted(wallet_of, entry["index"], "left"))
        high = int(np.searchsorted(wallet_of, entry["index"], "right"))
        v1_rows, v2_rows = rows("v1", low, high), rows("v2", low, high)
        s = vc.compare_positions(v1_rows, v2_rows)
        for status, count in entry["v2_scored_rows_by_status"].items():
            s[f"v2_status_{status}"] += count
        trades.update(t)
        scored.update(s)
        per_wallet.append({"index": entry["index"], "trades": dict(t), "scored_positions": dict(s)})
        group = groups["complete" if entry["complete"] else "incomplete"]
        group["wallets"] += 1
        group["bands"].update(vc.difference_bands(v1_rows, v2_rows))
        k1, k2 = {r["conditionId"]: r for r in v1_rows}, {r["conditionId"]: r for r in v2_rows}
        group["v1_only"].update(vc.only_position_profile([k1[k] for k in k1.keys() - k2.keys()], payout_of))
        group["v2_only"].update(vc.only_position_profile([k2[k] for k in k2.keys() - k1.keys()], payout_of))
        group["both_v2_rows"].update(vc.only_position_profile([k2[k] for k in k1.keys() & k2.keys()], payout_of))
    stamp = now()
    keys_doc = {"prespecification_commit": vc.PRESPEC_COMMIT, "section": "6.2", "created_utc": stamp,
                "v1_wallets": document["v1_wallets"], "v2_complete_wallets": document["v2_complete_wallets"],
                "compared_wallets": len(document["wallets"]),
                "v1_wallets_without_v2": document["v1_wallets"] - len(document["wallets"]),
                "trade_keys_on_v1_dates": dict(trades),
                "positions_on_conditions_settled_in_scoring_window": dict(scored), "per_wallet": per_wallet}
    bands_doc = {"exploratory": True, "prespecification_commit": vc.PRESPEC_COMMIT, "section": "6.2",
                 "created_utc": stamp, "compared_wallets": len(document["wallets"]),
                 "groups": {name: {"wallets": g["wallets"],
                                   **{part: dict(sorted(g[part].items()))
                                      for part in ("bands", "v1_only", "v2_only", "both_v2_rows")}}
                            for name, g in groups.items()}}
    return keys_doc, bands_doc


# ------------------------------------------------------------------- policy replays from facts

class FactSource:
    """role() and declared() over one fact set, for FactsContext and FrozenQuotes."""

    def __init__(self, resolve, index_name: str, arm: str):
        self.resolve, self.index_path, self.arm = resolve, resolve(index_name), arm

    def role(self, role: str) -> Path:
        if role != "expansion_" + self.arm:
            invalid(f"unexpected role for a fact set: {role}")
        return self.index_path

    def declared(self, name: str) -> Path:
        return self.resolve(name)


def by_day(selection: dict, names: dict) -> dict:
    return {day: {names[s["unit"]].lower() for s in selection["slots"] if s["day"] == day}
            for day in selection["days"]}


def leader_addresses(ledger_path: Path, v1_follows_path: Path) -> dict[str, str]:
    """Pseudonym -> address of each leader, by joining the ledger rows to the frl-v1 follow facts."""
    key = lambda row: (row["conditionId"], row["outcome_side"], row["trade_ts"], row["entry_ts"])
    v1 = {}
    for row in read_json(v1_follows_path)["rows"]:
        if key(row) in v1:
            invalid("frl-v1 follow facts repeat a trade key")
        v1[key(row)] = row["leader_wallet"]
    aliases: dict[str, str] = {}
    for row in read_json(ledger_path)["trades"]:
        address = v1.get(key(row))
        if address is None:
            invalid("a ledger trade has no frl-v1 follow fact")
        if aliases.setdefault(row["leader_wallet"], address) != address:
            invalid("a leader pseudonym maps to two addresses")
    if len(set(aliases.values())) != len(aliases):
        invalid("two leader pseudonyms map to one address")
    return aliases


def ledger_quotes(rows: list[dict]) -> dict:
    """methods_expansion_runner.frozen_quotes, from first-release follow facts (with addresses)."""
    from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key
    return {event_key(row): {"t": int(row["oracle_price_ts"]), "p": float(row["follower_mid_price"]),
                             "source": "history" if row["price_source"] == "oracle_history" else "trades"}
            for row in rows}


class V1Baseline:
    """Published Days 1-60 selection, follows, and ledger quotes, from the frl-v1 data bundle."""

    def __init__(self, v1_bundle, work: Path):
        from copy_trading_repro_expansion import FactsContext
        from analysis.studies.d1_rebuild.follow_cap_binding_audit import event_key
        from analysis.studies.d1_rebuild.methods_expansion_simulator import Selection

        rows = read_json(v1_bundle.role("follows_prospective"))["rows"]
        self.frozen_quotes = ledger_quotes(rows)
        published = [row for row in rows if row["price_source"] == "oracle_history"]
        self.keys = {event_key(row) for row in published}
        self.published_wallets = [str(row["leader_wallet"]).lower() for row in published]
        context = FactsContext(v1_bundle, ARM_OF_RERUN, work / "v1_prospective60")
        try:
            _, selection = context.select(Selection())
            self.top_ten = by_day(selection, context.wallets)
        finally:
            context.db.close()


def run_policy(context, selection, client, evidence: Path, frozen: dict):
    from analysis.studies.d1_rebuild import methods_expansion_runner as runner
    from analysis.studies.d1_rebuild.methods_expansion_evidence import candidate_records
    from analysis.studies.d1_rebuild.methods_expansion_simulator import Execution

    client.current_context, client.active_case = context, "frl-r1-replay"
    result = runner.run_case(context, selection, Execution(), client, evidence, frozen)
    accepted = [row for row in candidate_records(evidence / result["evidence_file"])
                if row["first_exit"] == "accepted" and row["source"] == "history"]
    return result, accepted


def replay_rerun(resolve, name: str, v1: V1Baseline, work: Path, section: str) -> tuple[dict, list[str]]:
    """The output of frl_r1_v1_v2_compare.rerun for fact set ``reruns/<name>``, and the accepted wallets."""
    from copy_trading_repro_expansion import FactsContext, FrozenQuotes
    from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import PRESPEC_COMMIT, jaccard
    from analysis.studies.d1_rebuild.leader_price_floor_audit import apply_floor
    from analysis.studies.d1_rebuild.methods_expansion_simulator import Selection, return_summary

    source = FactSource(resolve, f"reruns/{name}/index.json", ARM_OF_RERUN)
    context = FactsContext(source, ARM_OF_RERUN, work / name / "context")
    client = FrozenQuotes(source, source.index_path, work / name, set())
    evidence = work / name / "evidence"
    evidence.mkdir(parents=True)
    try:
        result, accepted = run_policy(context, Selection(), client, evidence, v1.frozen_quotes)
        _, new_selection = context.select(Selection())
    finally:
        client.close()
        context.db.close()
    wallets = context.wallets
    new_keys = {(row["action_ts"], wallets[row["unit"]].lower(), row["conditionId"], row["label"]) for row in accepted}
    top1, top2 = v1.top_ten, by_day(new_selection, wallets)
    days = sorted(set(top1) & set(top2))
    scores = [jaccard(top1[d], top2[d]) for d in days]
    priced, _ = apply_floor(accepted, "leader_fill_floor", 0.01)
    floor = return_summary(priced)
    document = {
        "prespecification_commit": PRESPEC_COMMIT, "section": section, "created_utc": now(),
        "case_id": result["case_id"], "first_exit": result["first_exit"],
        "daily_top_ten_jaccard": {"days": len(days), "mean": statistics.fmean(scores), "minimum": min(scores),
                                  "days_identical": sum(s == 1.0 for s in scores)},
        "distinct_selected_wallets": {"v1": len(set().union(*top1.values())), "new": len(set().union(*top2.values()))},
        "accepted_follows": {"v1": len(v1.keys), "new": len(new_keys), "both": len(v1.keys & new_keys),
                             "v1_only": len(v1.keys - new_keys), "new_only": len(new_keys - v1.keys)},
        "stub": {k: result["full_support"][k] for k in ("n", "leaders", "mean_pct", "ci95", "effective_hhi")},
        "stub_equal_leader_pct": result["full_support"]["equal_leader"]["mean_pct"],
        "floor": {k: v for k, v in floor.items() if k in ("n", "leaders", "mean_pct", "ci95")},
        "floor_equal_leader_pct": floor["equal_leader"]["mean_pct"],
    }
    return document, [wallets[row["unit"]].lower() for row in accepted]


def leaders_document(v1: V1Baseline, runs: dict[str, list[str]]) -> dict:
    """frl_r1_v1_v2_compare.run_leaders for finished replays."""
    from analysis.studies.d1_rebuild.frl_r1_v1_v2_compare import PRESPEC_COMMIT, leader_overlap
    return {"exploratory": True, "prespecification_commit": PRESPEC_COMMIT, "created_utc": now(),
            "published": {"trades": len(v1.published_wallets), "leaders": len(set(v1.published_wallets))},
            "runs": {name: leader_overlap(v1.published_wallets, accepted) for name, accepted in runs.items()}}


def midrange_context_class():
    import numpy as np
    from copy_trading_repro_expansion import FactsContext
    from analysis.studies.d1_rebuild.frl_r1_midrange import METRIC, MidrangeContext

    class MidrangeFacts(FactsContext):
        """First-release facts of one arm, plus the extra candidate trades and each score row's average price."""

        def _features(self, metric: str, lookback: int) -> list:
            # MidrangeContext._features calls super() for other metrics, which needs a MidrangeContext instance.
            if metric != METRIC:
                return super()._features(metric, lookback)
            return MidrangeContext._features(self, metric, lookback)

        def __init__(self, v1_bundle, arm: str, directory: Path, resolve, index: dict):
            super().__init__(v1_bundle, arm, directory)
            slots = {tuple(row) for row in json_lines(resolve(index["supported_slots"]))}
            if slots & self.supported_slots:
                invalid("extra slots repeat first-release slots")
            self.supported_slots |= slots
            pending = []
            for row in json_lines(resolve(index["trades"])):
                if len(row) != 14 or row[1] not in self.wallets or row[7] != "BUY" or (row[3], row[1]) not in slots:
                    invalid("invalid extra candidate trade")
                pending.append(row)
            self.db.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", pending)
            self.db.commit()
            prices = {}
            for identity, price in json_lines(resolve(index["average_prices"])):
                prices[identity] = np.nan if price is None else float(price)
            per_unit = defaultdict(list)
            v1_index = read_json(v1_bundle.role("expansion_" + arm))
            for row in json_lines(v1_bundle.declared(v1_index["scores"])):
                if row[0] not in prices:
                    invalid(f"no average-price record for score row {row[0]}")
                per_unit[row[1]].append(prices[row[0]])
            self.average_prices = {unit: np.array(per_unit.get(unit, []), dtype=float) for unit in self.wallets}
            for unit, array in self.average_prices.items():
                if len(array) != len(self.score_columns[unit]):
                    invalid(f"average prices do not align with the score rows of unit {unit}")
            self.missing_average_prices = int(sum(np.isnan(array).sum() for array in self.average_prices.values()))

    return MidrangeFacts


def replay_midrange_arm(resolve, v1_bundle, arm: str, work: Path) -> dict:
    """run_arm of frl_r1_midrange for one arm, from facts."""
    from copy_trading_repro_expansion import FrozenQuotes
    from analysis.studies.d1_rebuild import frl_r1_midrange as mr
    from analysis.studies.d1_rebuild.methods_expansion_simulator import DAY, Selection

    index_name = f"midrange/{arm}/index.json"
    index = read_json(resolve(index_name))
    context = midrange_context_class()(v1_bundle, arm, work / arm / "context", resolve, index)
    client = FrozenQuotes(FactSource(resolve, index_name, arm), resolve(index_name), work / arm, set())
    ledger = "follows_historical" if arm == "historical" else "follows_prospective"
    frozen = ledger_quotes(read_json(v1_bundle.role(ledger))["rows"])
    evidence = work / arm / "evidence"
    evidence.mkdir(parents=True)
    out = {"arm": arm, "missing_average_prices": context.missing_average_prices,
           "quote_dependency_sha256": client.dependency_fingerprint}
    try:
        for label, selection in (("baseline_brier", Selection()), ("midrange_brier", Selection(metric=mr.METRIC))):
            result, accepted = run_policy(context, selection, client, evidence, frozen)
            _, chosen = context.select(selection)
            eligible = [count for day, count in zip(chosen["days"], chosen["eligible_counts"], strict=True)
                        if context.start // DAY <= day <= context.end // DAY]
            out[label] = {"case_id": result["case_id"], "evidence_sha256": result["evidence_sha256"],
                          "first_exit": result["first_exit"], **mr.table_cells(result, accepted, eligible)}
    finally:
        client.close()
        context.db.close()
    expected_n, expected_mean = mr.PUBLISHED_BASELINE[arm]
    baseline = out["baseline_brier"]
    out["baseline_parity"] = {"expected_n": expected_n, "expected_stub_mean_pct": expected_mean,
                              "observed_n": baseline["n"], "observed_stub_mean_pct": baseline["stub_mean_pct"],
                              "passed": baseline["n"] == expected_n
                              and abs(baseline["stub_mean_pct"] - expected_mean) < 0.005}
    return out


def midrange_document(arms: dict) -> dict:
    from analysis.studies.d1_rebuild import frl_r1_midrange as mr
    return {"prespecification_commit": mr.PRESPEC_COMMIT,
            "rule": {"metric": mr.METRIC, "average_price_band": list(mr.MIDRANGE), "lookback_days": 90,
                     "minimum_positions": 10, "top_k": 10},
            "updated_utc": now(), "arms": arms}


# ------------------------------------------------------------------ rebuild-accuracy check (S3)

VALIDATION_RUNS = {  # output: (minimum gap minutes, maximum gap minutes, previous hours)
    "rebuild_validation.json": (1, 30, 1),
    "rebuild_validation_trade_prints.json": (1, 30, 1),
    "rebuild_validation_6h.json": (30, 360, 6),
}


def hours_back(hour: str, previous: int) -> list[str]:
    from analysis.studies.d1_rebuild.frl_r1_book_validation import previous_hour
    out = [hour]
    for _ in range(previous):
        out.insert(0, previous_hour(out[0]))
    return out


def validation_records(con, hour: str, paths: list[str], min_gap: int, max_gap: int) -> list[dict]:
    from analysis.studies.d1_rebuild import frl_r1_book_validation as bv
    return bv.validate_hour(con, hour, paths, min_gap_ms=min_gap * 60_000, max_gap_ms=max_gap * 60_000)


def validation_summary(records: list[dict], hours: list[str], min_gap: int, max_gap: int, previous: int) -> dict:
    """The summary of frl_r1_book_validation.run (Section 2.9; amendment A8; exploratory trade prints)."""
    from analysis.studies.d1_rebuild.frl_r1_book_validation import GAP_BANDS, PRESPEC_COMMIT, rates
    summary = {"prespecification_commit": PRESPEC_COMMIT, "hours": hours, "assets": len(records),
               "gap_minutes": [min_gap, max_gap], "previous_hours": previous}
    for key in ("stated_sell_is_ask", "reversed_buy_is_ask", "snapshot_only"):
        summary[key] = {"all": rates(records, key),
                        **{band: rates([r for r in records if r["gap_band"] == band], key)
                           for _, band in GAP_BANDS if any(r["gap_band"] == band for r in records)}}
    quiet = [r for r in records if not r["trade_print_within_1s_before_s2"]]
    summary["exploratory_without_trade_print_within_1s"] = {
        "assets": len(quiet), **{key: {"all": rates(quiet, key),
                                       **{band: rates([r for r in quiet if r["gap_band"] == band], key)
                                          for _, band in GAP_BANDS if any(r["gap_band"] == band for r in quiet)}}
                                 for key in ("stated_sell_is_ask", "snapshot_only")}}
    return {"summary": summary, "records": records}


def validation_results(resolve, folder: str = "book_validation") -> dict[str, dict]:
    """The three rebuild-accuracy outputs from the hour extracts (the drawn hours follow the seed)."""
    import duckdb
    from analysis.studies.d1_rebuild import frl_r1_book_validation as bv
    from analysis.studies.d1_rebuild.frl_r1_book_extract import file_name, load_sums

    sums = load_sums(resolve("order_book/pmxt_v2_SHA256SUMS.txt"))
    hours = bv.draw_hours(sums)
    out = {}
    for output, (min_gap, max_gap, previous) in VALIDATION_RUNS.items():
        con = duckdb.connect()
        records = []
        for hour in hours:
            paths = [str(resolve(f"{folder}/hours/{h}.parquet")) for h in hours_back(hour, previous)
                     if file_name(h) in sums]
            records += validation_records(con, hour, paths, min_gap, max_gap)
        out[output] = validation_summary(records, hours, min_gap, max_gap, previous)
    return out


# --------------------------------------------------------------------------- receipt check (S6)

class RecordedRPC:
    """Serves the Polygon JSON-RPC replies recorded when the receipt check ran online."""

    url = "https://polygon.gateway.tenderly.co"
    replies: dict = {}

    def __init__(self, *args, **kwargs):
        self.calls = 0

    @staticmethod
    def key(method: str, params: list) -> str:
        return json.dumps([method, params], sort_keys=True, separators=(",", ":"))

    def post(self, method: str, params: list):
        self.calls += 1
        try:
            return self.replies[self.key(method, params)]
        except KeyError:
            invalid(f"no recorded RPC reply for {method} {params}")


def receipt_result(resolve, ledger: Path, evidence: Path, feeds: Path, aliases: dict, book_records: Path,
                   out: Path, folder: str = "receipts") -> dict:
    """frl_r1_other_buyers.run_receipts with the recorded RPC replies (Section 3.2)."""
    import tempfile
    from types import SimpleNamespace
    from analysis.studies.d1_rebuild import frl_r1_entry_timing, frl_r1_other_buyers

    recorded = read_json(resolve(f"{folder}/rpc_replies.json"))
    RecordedRPC.replies = {RecordedRPC.key(row["method"], row["params"]): row["result"] for row in recorded["replies"]}
    original = frl_r1_entry_timing.RPC
    frl_r1_entry_timing.RPC = RecordedRPC
    try:
        with tempfile.TemporaryDirectory() as scratch:
            alias_map = Path(scratch) / "leader_alias_map.json"
            alias_map.write_text(json.dumps(aliases), encoding="utf-8")
            frl_r1_other_buyers.run_receipts(SimpleNamespace(
                ledger=ledger, evidence=evidence, feeds=feeds, alias_map=alias_map, book_records=book_records, out=out))
    finally:
        frl_r1_entry_timing.RPC = original
    return read_json(out)


# ------------------------------------------------------------------------ World Cup check (S13)

def world_cup_result(resolve, book_records: dict, folder: str = "world_cup") -> dict:
    """Section 2.10: best-ask agreement with the World Cup audit on the trades that both observe."""
    from analysis.studies.d1_rebuild.frl_r1_book_check import world_cup_cross_check
    rows = read_json(resolve(f"{folder}/l2_entry_book_audit_20261130_follows.json.gz"))
    return {"prespecification_commit": "18755d8", "section": "2.10",
            "inputs": {"book_check_records": "frl_r1_book_check_records.json.gz",
                       "world_cup_audit": "l2_entry_book_20261130/l2_entry_book_audit_20261130_follows.json.gz"},
            **{variant: world_cup_cross_check(book_records["records"], rows, variant)
               for variant in ("R1@t_p", "R3@t_p")}}
