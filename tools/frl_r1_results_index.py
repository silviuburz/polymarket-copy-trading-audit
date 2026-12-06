"""Results index for Part 2 (order-book, oracle-timing, midrange, and API checks).

Each entry gives the value as printed, the quantity, the output JSON and field (or the formula
over stored fields), and the paper item. ``--check`` recomputes each value from the reference
outputs in analysis/metrics_v2/frl_r1_book_check_20261202/ and compares it with the printed text;
where the manuscript sources are present, it also checks that each printed value occurs in the
named document. ``--write`` renders Part 2 of RESULTS_INDEX.md from the same entries, so the index
and the check cannot differ; it replaces only Part 2 and keeps Part 1. The runner
(tools/reproduce_frl_r1.py) recomputes every output listed here from the frozen inputs, except the
stored calibration reading that the section "Not package outputs" describes.

    python tools/frl_r1_results_index.py --check
    python tools/frl_r1_results_index.py --write RESULTS_INDEX.md
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
import posixpath
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "analysis/metrics_v2/frl_r1_book_check_20261202"
REF_LINK = "analysis/metrics_v2/frl_r1_book_check_20261202"
CONTRACT = Path(__file__).with_name("frl_r1_reproduction_contract.json")
DOCUMENTS = {"paper": ROOT / "docs/research/paper_copy_trading/DRAFT_copy_trading_FRL.md",
             "response": ROOT / "docs/research/paper_copy_trading/FRL_R1_RESPONSE_DRAFT_2026-12-02.md",
             "response_r2": ROOT / "docs/research/paper_copy_trading/FRL_R2_RESPONSE_DRAFT_2026-12-06.md"}

BOOK, BOOK6 = "frl_r1_book_check_summary.json", "frl_r1_book_check_summary_6h.json"
BUYERS, TIMING = "frl_r1_other_buyers_summary.json", "frl_r1_entry_timing_summary.json"
CAPTURE, KEYS, BANDS = "frl_r1_capture_check.json", "frl_r1_v1_v2_keys.json", "frl_r1_v1_v2_bands.json"
V2RUN, TAKER, ALLLEGS = "frl_r1_v1_v2_rerun.json", "frl_r1_rebuild_taker_rerun.json", "frl_r1_rebuild_all_legs_rerun.json"
LEADERS, LEADERS_ALL = "frl_r1_rerun_leaders.json", "frl_r1_rerun_leaders_all_legs.json"
MID, LEDGER, PROBE = "frl_r1_midrange_summary.json", "frl_r1_ledger_numbers.json", "frl_r1_midpoint_probe.json"
VALID, VALID6, RECEIPTS = "rebuild_validation.json", "rebuild_validation_6h.json", "frl_r1_receipt_check.json"
REOPEN, UMA = "frl_r1_open_status_r6.json", "frl_r1_uma_proposals.json"
WORLD_CUP = "frl_r1_world_cup_cross_check.json"
CALIB, RECORDS = "calibration_probe_2026-05-15T12.json", "frl_r1_book_check_records.json.gz"
# Outside the revision folder: the World Cup audit summary that the cross-check reads, and outputs of the
# first release (recomputed by tools/reproduce_copy_trading.py) behind some numbers of the revision text.
WC_AUDIT = "../l2_entry_book_20261130/l2_entry_book_audit_20261130.json"
CASES, PRIMARY = "../leader_price_floor_cases_20261119.json", "../leader_price_floor_primary_20261119.json"
CONDITION = "../condition_legacy_exclusion_audit.json"
WALLET_CLOCK = "../rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json"

FORMATS = {
    "n": lambda v: f"{v:,}",
    "share": lambda v: f"{100 * v:.1f}%",
    "share2": lambda v: f"{100 * v:.2f}%",
    "pct": lambda v: f"{v:.1f}%",
    "signed": lambda v: f"{v:+.2f}%",
    "pp": lambda v: f"{v:+.2f} pp",
    "ci": lambda v: f"[{v[0]:+.2f}, {v[1]:+.2f}]",
    "f0": lambda v: f"{v:.0f}",
    "f1": lambda v: f"{v:.1f}",
    "f2": lambda v: f"{v:.2f}",
    "f3": lambda v: f"{v:.3f}",
    "share0": lambda v: f"{100 * v:.0f}%",
}


def load(name: str):
    path = REFERENCE / name
    opener = gzip.open if name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def get(doc, path: str):
    for part in path.strip("/").split("/"):
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


class Index:
    def __init__(self):
        self.entries = []

    def add(self, item: str, quantity: str, shown: str, source: str, field: str, value, fmt: str, where="paper"):
        """``value`` is a stored field (when it equals ``field``) or a callable of the loaded outputs."""
        self.entries.append({"item": item, "quantity": quantity, "shown": shown, "source": source,
                             "field": field, "value": value, "fmt": fmt, "where": where})

    def field(self, item, quantity, shown, source, path, fmt, where="paper"):
        self.add(item, quantity, shown, source, f"`{path}`", lambda docs: get(docs[source], path), fmt, where)


def entries() -> list[dict]:
    ix = Index()
    f = ix.field
    status = lambda group, key: f"/R1@t_p/status/{group}/{key}"
    observed = lambda doc, rule, group: sum(doc[rule]["status"][group][k] for k in ("empty_ask_side", "thin", "usable"))

    # Section 2.1 and Section 3 (main text)
    s21, s3 = "Section 2.1", "Section 3"
    for label, key, shown, fmt in (("median", "median", "84.5", "f1"), ("25th percentile", "p25", "70.7", "f1"),
                                   ("75th percentile", "p75", "100.9", "f1"), ("maximum", "max", "120", "f0")):
        f("Section 2.1, Table 1 note", f"time from the leader's purchase to t_p, {label} (minutes)", shown, LEDGER,
          f"/elapsed_leader_buy_to_t_p_minutes/{key}", fmt)
    f(s21, "share of baseline top-ten scored positions in a daily snapshot taken before T_d", "2.4%",
      CAPTURE, "/published_top_ten/totals/share_seen_before", "share")
    f(s3, "trades with m < p_leader", "92.4%", LEDGER, "/pct_mid_below_leader", "pct")
    f(s3, "trades where the floor raises the entry price, m + c < p_leader", "86.4%", LEDGER,
      "/pct_mid_plus_premium_below_leader", "pct")
    ix.add(s3, "trades with no book at most 30 minutes old (R1: not captured or stale)", "971", BOOK,
           "sum of `/R1@t_p/status/all/{missing_hour,not_captured,identity_conflict,stale}`",
           lambda d: sum(d[BOOK]["R1@t_p"]["status"]["all"][key]
                         for key in ("missing_hour", "not_captured", "identity_conflict", "stale")), "n")
    ix.add(s3, "trades with a book at most 30 minutes old (R1: no ask, thin, or usable)", "499", BOOK,
           "sum of `/R1@t_p/status/all/{empty_ask_side,thin,usable}`", lambda d: observed(d[BOOK], "R1@t_p", "all"), "n")
    f(s3, "of those, books with no ask", "354", BOOK, "/R1@t_p/status/all/empty_ask_side", "n")
    f(s3, "usable books (at least $100 offered)", "132", BOOK, "/R1@t_p/usable_all/n", "n")
    f(s3, "usable books: archived-price mean return", "+7.09%", BOOK, "/R1@t_p/usable_all/returns_stub/mean_pct", "signed")
    f(s3, "usable books: floor mean return", "-6.62%", BOOK, "/R1@t_p/usable_all/returns_floor/mean_pct", "signed")
    f(s3, "usable books: mean return at the $100 book price", "-7.18%", BOOK, "/R1@t_p/usable_all/returns_book/mean_pct", "signed")
    f(s3, "trades with an outcome proposal before t_p", "1,314", TIMING, "/public_status/all/all/proposal_before_entry", "n")
    f(s3, "open trades with no proposal before entry", "148", TIMING, "/a_open_and_no_proposal_before_entry/n", "n")
    f(s3, "those trades: archived-price mean return", "+11.12%", TIMING,
      "/a_open_and_no_proposal_before_entry/all/returns_stub/mean_pct", "signed")
    f(s3, "those trades: floor mean return", "-1.28%", TIMING,
      "/a_open_and_no_proposal_before_entry/all/returns_floor/mean_pct", "signed")
    ix.add("Section 5", "usable books of the two most active wallets, of their trades", "63 of the 1,329", BOOK,
           "`/R1@t_p/usable_G1/n` of the sum of `/R1@t_p/status/G1/*`",
           lambda d: f"{d[BOOK]['R1@t_p']['usable_G1']['n']} of the {sum(d[BOOK]['R1@t_p']['status']['G1'].values()):,}",
           None)
    ix.add("Section 6", "usable books, of all Days 1-60 copied trades", "132 of 1,470", BOOK,
           f"`/R1@t_p/usable_all/n` of `/n` of `{TIMING}`",
           lambda d: f"{d[BOOK]['R1@t_p']['usable_all']['n']} of {d[TIMING]['n']:,}", None)

    # Table 4 midrange row, its note, and Section 4.2
    t4 = "Table 4, midrange row"
    hist, p150 = "/arms/historical/midrange_brier", "/arms/prospective150/midrange_brier"
    f(t4, "historical: distinct selected wallets", "223", MID, f"{hist}/selected_wallets", "n")
    f(t4, "historical: share of selected wallets with an accepted follow", "66.8%", MID, f"{hist}/active_pct", "pct")
    f(t4, "historical: direct follows", "7,492", MID, f"{hist}/n", "n")
    f(t4, "historical: floor mean", "-11.23%", MID, f"{hist}/floor_mean_pct", "signed")
    f(t4, "historical: archived-price mean", "-8.80%", MID, f"{hist}/stub_mean_pct", "signed")
    f(t4, "Days 1-150: distinct selected wallets", "66", MID, f"{p150}/selected_wallets", "n")
    f(t4, "Days 1-150: share with an accepted follow", "54.5%", MID, f"{p150}/active_pct", "pct")
    f(t4, "Days 1-150: direct follows", "2,902", MID, f"{p150}/n", "n")
    f(t4, "Days 1-150: effective number of leaders (G_HHI)", "2.53", MID, f"{p150}/effective_hhi", "f2")
    f(t4, "Days 1-150: floor mean", "-3.62%", MID, f"{p150}/floor_mean_pct", "signed")
    f(t4, "Days 1-150: floor 95% CI", "[-6.19, -1.05]", MID, f"{p150}/floor_ci95", "ci")
    f(t4, "Days 1-150: archived-price mean", "+0.80%", MID, f"{p150}/stub_mean_pct", "signed")
    f(t4, "Days 1-150: floored equal-leader mean", "-22.19%", MID, f"{p150}/floor_equal_leader_pct", "signed")
    f("Table 4 note", "median wallets that qualify each day, Days 1-150", "631", MID,
      f"{p150}/daily_qualifying_wallets/median", "f0")
    f("Table 4 note", "minimum wallets that qualify on a day", "426", MID, f"{p150}/daily_qualifying_wallets/minimum", "n")
    p60 = "/arms/prospective60/midrange_brier"
    for label, shown, path, fmt in (
            ("Days 1-60: median wallets that qualify each day", "722.5", f"{p60}/daily_qualifying_wallets/median", "f1"),
            ("Days 1-60: minimum wallets that qualify on a day", "693", f"{p60}/daily_qualifying_wallets/minimum", "n"),
            ("historical: median wallets that qualify each day", "82", f"{hist}/daily_qualifying_wallets/median", "f0"),
            ("historical: minimum wallets that qualify on a day", "8", f"{hist}/daily_qualifying_wallets/minimum", "n"),
            ("Days 1-60: distinct selected wallets", "31", f"{p60}/selected_wallets", "n"),
            ("Days 1-60: followed leaders", "15", f"{p60}/leaders", "n"),
            ("Days 1-60: effective number of leaders (G_HHI)", "1.46", f"{p60}/effective_hhi", "f2"),
            ("Days 1-60: archived-price mean (also Section 4.2)", "-1.35%", f"{p60}/stub_mean_pct", "signed"),
            ("Days 1-60: floor mean", "-2.33%", f"{p60}/floor_mean_pct", "signed")):
        f("Table 4 note", f"midrange rule, {label}", shown, MID, path, fmt)

    # Appendix E text and tables
    ae = "Appendix E text"
    f(ae, "R1 rebuild: best ask equal to the later snapshot", "84.8%", VALID,
      "/summary/stated_sell_is_ask/all/best_ask_equal/share", "share")
    f(ae, "R1 rebuild: $100 average ask price within 0.5 cent", "86.4%", VALID,
      "/summary/stated_sell_is_ask/all/vwap_within_half_cent/share", "share")
    f(ae, "R1 rebuild: same decision whether $100 can be filled", "96.1%", VALID,
      "/summary/stated_sell_is_ask/all/fill_outcome_equal/share", "share")
    f(ae, "gaps of 30 minutes to six hours: $100 price within 0.5 cent", "87.1%", VALID6,
      "/summary/stated_sell_is_ask/all/vwap_within_half_cent/share", "share")
    ix.add(ae, "calibration hour before the window: 99th percentile of the gaps between snapshots of a token, rounded "
           "up (minutes; a stored reading, see 'Not package outputs')", "28", CALIB,
           "`/book_gap_seconds_q10_q25_q50_q75_q90_q99/5` / 60, rounded up",
           lambda d: -(-d[CALIB]["book_gap_seconds_q10_q25_q50_q75_q90_q99"][-1] // 60), "f0")
    labels = (("not captured by the archive", "not_captured"), ("no snapshot within 30 minutes", "stale"),
              ("no ask at any price", "empty_ask_side"), ("less than $100 offered", "thin"),
              ("usable ($100 or more offered)", "usable"))
    shown_e1 = {"not_captured": ("368", "349", "19"), "stale": ("603", "554", "49"),
                "empty_ask_side": ("354", "351", "3"), "thin": ("13", "12", "1"), "usable": ("132", "63", "69")}
    for label, key in labels:
        for group, text, scope in zip(("all", "G1", "G2"), shown_e1[key],
                                      ("all trades", "two most active wallets", "other 13 leaders")):
            f("Table E.1", f"{label}; {scope}", text, BOOK, status(group, key), "n")
    e1n = "Table E.1 note"
    f(e1n, "not captured, on the archive's outage days", "357", BOOK, "/R1@t_p/status_by_period/degraded/not_captured", "n")
    f(e1n, "no ask, on other days", "338", BOOK, "/R1@t_p/status_by_period/other/empty_ask_side", "n")
    ix.add(e1n, "R6: trades with an observed book", "1,100", BOOK6, "sum of `/R6@t_p/status/all/{empty_ask_side,thin,usable}`",
           lambda d: observed(d[BOOK6], "R6@t_p", "all"), "n")
    f(e1n, "R6: observed books with no ask", "837", BOOK6, "/R6@t_p/status/all/empty_ask_side", "n")
    f(e1n, "R6: not captured", "368", BOOK6, "/R6@t_p/status/all/not_captured", "n")
    f(e1n, "R6: stale", "2", BOOK6, "/R6@t_p/status/all/stale", "n")
    wc = "/variants/observation_t_p|both_clocks|60s"
    f(e1n, "World Cup collector: Days 1-60 trades that it covers", "26", WC_AUDIT, f"{wc}/aligned_follows", "n")
    ix.add(e1n, "World Cup collector: of those, trades with no ask at t_p", "18", WC_AUDIT,
           f"`{wc}/aligned_follows` minus `{wc}/with_any_ask`",
           lambda d: (lambda v: v["aligned_follows"] - v["with_any_ask"])(get(d[WC_AUDIT], wc)), "n")
    f(e1n, "World Cup collector and the archive: trades that both observe", "4", WORLD_CUP,
      "/R1@t_p/counts/both_observed", "n")
    rows_e2 = (("R1, all", BOOK, "R1@t_p", "all", ("132 (15)", "41.7%", "+7.09%", "-6.62%", "-7.18%", "-0.56 pp", "[-2.56, +1.44]")),
               ("R1, two most active wallets", BOOK, "R1@t_p", "G1", ("63 (2)", "14.3%", "+17.38%", "-10.71%", "-12.38%", "-1.67 pp", None)),
               ("R1, other 13 leaders", BOOK, "R1@t_p", "G2", ("69 (13)", "66.7%", "-2.31%", "-2.88%", "-2.42%", "+0.46 pp", None)),
               ("R1 at t + Delta, all", BOOK, "R1@t_plus_delta", "all",
                ("136 (15)", "44.1%", "+8.88%", "-2.18%", "-2.89%", "-0.70 pp", "[-3.63, +2.23]")),
               ("R2, all", BOOK, "R2@t_p", "all", ("30 (10)", "53.3%", "-11.04%", "-14.04%", "-12.81%", "+1.23 pp", "[-0.43, +2.88]")),
               ("R3, all", BOOK, "R3@t_p", "all", ("60 (11)", "45.0%", "-5.96%", "-14.84%", "-14.00%", "+0.84 pp", "[-0.05, +1.72]")),
               ("R4, all", BOOK, "R4@t_p", "all", ("60 (11)", "46.7%", "-5.96%", "-14.84%", "-13.99%", "+0.86 pp", "[-0.02, +1.74]")),
               ("R5, all", BOOK6, "R5@t_p", "all", ("217 (15)", "38.2%", "+7.39%", "-5.65%", "-5.67%", "-0.03 pp", "[-1.55, +1.49]")),
               ("R6, all", BOOK6, "R6@t_p", "all", ("223 (15)", "39.5%", "+6.76%", "-5.92%", "-5.93%", "-0.01 pp", "[-1.51, +1.49]")))
    for label, source, rule, group, shown in rows_e2:
        cell = f"/{rule}/usable_{group}"
        ix.add("Table E.2", f"{label}: usable trades (leaders)", shown[0], source,
               f"`{cell}/n` (`{cell}/returns_stub/leaders`)",
               lambda d, s=source, c=cell: f"{get(d[s], c + '/n')} ({get(d[s], c + '/returns_stub/leaders')})", None)
        f("Table E.2", f"{label}: asks at or below m + c fill the full $100", shown[1], source,
          f"{cell}/share_full_100_le_stub", "share")
        f("Table E.2", f"{label}: archived-price", shown[2], source, f"{cell}/returns_stub/mean_pct", "signed")
        f("Table E.2", f"{label}: floor", shown[3], source, f"{cell}/returns_floor/mean_pct", "signed")
        f("Table E.2", f"{label}: book price", shown[4], source, f"{cell}/returns_book/mean_pct", "signed")
        f("Table E.2", f"{label}: book minus floor", shown[5], source, f"{cell}/returns_book_minus_floor/mean_pct", "pp")
        if shown[6]:
            f("Table E.2", f"{label}: book minus floor, 95% CI", shown[6], source, f"{cell}/returns_book_minus_floor/ci95", "ci")
    e2n = "Table E.2 note"
    f(e2n, "R1 usable books: average price of a $100 buy at or below m + c", "43.2%", BOOK,
      "/R1@t_p/usable_all/share_p_book_le_stub", "share")
    f(e2n, "R1 usable books: $100 book price at or below the leader's fill", "42.4%", BOOK,
      "/R1@t_p/usable_all/share_p_book_le_leader", "share")
    ix.add(e2n, "copied trades of the two most active wallets (all R1 statuses)", "1,329", BOOK,
           "sum of `/R1@t_p/status/G1/*`", lambda d: sum(d[BOOK]["R1@t_p"]["status"]["G1"].values()), "n")
    probe = "/summary/all"
    f("Appendix E text", "observed books with bids and asks", "137", PROBE, f"{probe}/cases/two_sided", "n")
    f("Appendix E text", "of which m is within 0.5 cent of the midpoint", "122", PROBE, f"{probe}/two_sided_m_matches_mid", "n")
    f("Appendix E text", "books with bids and no ask", "353", PROBE, f"{probe}/cases/no_ask", "n")
    f("Appendix E text", "of which m is within 0.5 cent of (best bid + 1) / 2", "331", PROBE,
      f"{probe}/no_ask_m_matches_bid_to_one_mid", "n")
    rows_e3 = (("all, taker legs", "all", "taker_only", ("38 of 1,338", "15.8%", "-7.54%", "+2.77%", "-7.63%")),
               ("all, all legs", "all", "all_legs", ("41 of 1,338", "19.5%", "-4.27%", "+5.28%", "-6.51%")),
               ("two most active wallets, taker legs", "G1", "taker_only", ("32 of 1,266", "3.1%", "-2.93%", "+9.41%", "-2.93%")),
               ("other 13 leaders, taker legs", "G2", "taker_only", ("6 of 72", "83.3%", "-32.18%", "-32.65%", "-32.73%")))
    for label, group, legs, shown in rows_e3:
        scope, cell = f"/no_usable_book:{group}", f"/no_usable_book:{group}/W1:{legs}"
        ix.add("Table E.3", f"{label}: trades with another buyer", shown[0], BUYERS,
               f"`{cell}/with_buyer_legs` of `{scope}/trades`",
               lambda d, c=cell, s=scope: f"{get(d[BUYERS], c + '/with_buyer_legs')} of {get(d[BUYERS], s + '/trades'):,}", None)
        f("Table E.3", f"{label}: average price at or below m + c", shown[1], BUYERS, f"{cell}/share_vwap_le_stub", "share")
        f("Table E.3", f"{label}: return at that price", shown[2], BUYERS, f"{cell}/vwap_returns/mean_pct", "signed")
        f("Table E.3", f"{label}: archived-price", shown[3], BUYERS, f"{cell}/stub_returns_same_trades/mean_pct", "signed")
        f("Table E.3", f"{label}: floor", shown[4], BUYERS, f"{cell}/floor_returns_same_trades/mean_pct", "signed")
    f("Table E.3 note", "seeded buyer legs whose receipt matches (status, time, token received)", "Twenty", RECEIPTS,
      "/summary/received_at_least_feed_size", None)
    bands_e4 = (("0-1 hour", "0-1h", ("977", "977", "150", "0")), ("1-6 hours", "1-6h", ("286", "252", "94", "26")),
                ("6-24 hours", "6-24h", ("110", "67", "59", "43")), ("24+ hours", "24h+", ("97", "18", "97", "79")))
    for label, band, shown in bands_e4:
        ix.add("Table E.4", f"{label}: trades", shown[0], TIMING, f"sum of `/public_status/holding_band/{band}/*`",
               lambda d, b=band: sum(d[TIMING]["public_status"]["holding_band"][b].values()), "n")
        f("Table E.4", f"{label}: outcome proposed before t_p", shown[1], TIMING,
          f"/public_status/holding_band/{band}/proposal_before_entry", "n")
        f("Table E.4", f"{label}: trading seen at or after t_p", shown[2], TIMING, f"/open_status/holding_band/{band}/open", "n")
        ix.add("Table E.4", f"{label}: trading seen, no proposal before t_p", shown[3], TIMING,
               f"`/a_open_and_no_proposal_before_entry/by_holding_band/{band}` (0 if absent)",
               lambda d, b=band: d[TIMING]["a_open_and_no_proposal_before_entry"]["by_holding_band"].get(b, 0), "n")
    f("Table E.4", "all: trades", "1,470", TIMING, "/n", "n")
    f("Table E.4", "all: outcome proposed before t_p", "1,314", TIMING, "/public_status/all/all/proposal_before_entry", "n")
    f("Table E.4", "all: trading seen at or after t_p", "400", TIMING, "/open_status/all/all/open", "n")
    f("Table E.4", "all: trading seen, no proposal before t_p", "148", TIMING, "/a_open_and_no_proposal_before_entry/n", "n")
    e4n = "Table E.4 note"
    ix.add(e4n, "conditions linked to a UMA proposal", "1,457", UMA, "count of `/conditions/*` with `linked` and `n_proposals` > 0",
           lambda d: sum(c["linked"] and c["n_proposals"] > 0 for c in d[UMA]["conditions"].values()), "n")
    ix.add(e4n, "conditions whose first outcome proposal was replaced", "18", UMA,
           "count of `/conditions/*` with `earliest_with_outcome/price` != `payout`",
           lambda d: sum(c["earliest_with_outcome"]["price"] != c["payout"] for c in d[UMA]["conditions"].values()), "n")
    f(e4n, "their trades", "21", TIMING, "/first_outcome_proposal_differs_from_payout_trades", "n")
    f(e4n, "trades with a proposal before t_p if those count as none", "1,293", TIMING,
      "/proposal_before_entry_first_matches_payout/n", "n")
    f(e4n, "of the 977 that settle within one hour", "971", TIMING,
      "/proposal_before_entry_first_matches_payout/by_holding_band/0-1h", "n")
    f(e4n, "trades with no visible ask and no later fill", "309", TIMING, "/open_status/all/all/no_visible_ask_and_no_later_fill", "n")
    f(e4n, "trades that cannot be verified", "761", TIMING, "/open_status/all/all/cannot_verify", "n")
    f(e4n, "R6 book: of the 761, no ask", "445", REOPEN, "/moves_from_r1/cannot_verify->no_visible_ask_and_no_later_fill", "n")
    f(e4n, "R6 book: of the 761, trading seen", "18", REOPEN, "/moves_from_r1/cannot_verify->open", "n")
    f(e4n, "R6 book: still unverifiable", "298", REOPEN, "/open_status/cannot_verify", "n")
    f(e4n, "R6 book: of these, not captured by the archive", "296", REOPEN, "/cannot_verify_by_book_status/not_captured", "n")
    a = "/a_open_and_no_proposal_before_entry"
    f(e4n, "trading seen, no proposal: leaders' own return", "+3.51%", TIMING, f"{a}/all/returns_leader/mean_pct", "signed")
    f(e4n, "trading seen, no proposal: usable books", "80", TIMING, f"{a}/all/usable_books/n", "n")
    f(e4n, "usable books: archived-price", "+6.83%", TIMING, f"{a}/all/usable_books/returns_stub/mean_pct", "signed")
    f(e4n, "usable books: floor", "-4.21%", TIMING, f"{a}/all/usable_books/returns_floor/mean_pct", "signed")
    f(e4n, "usable books: book price", "-4.06%", TIMING, f"{a}/all/usable_books/returns_book/mean_pct", "signed")
    f(e4n, "trading seen, no proposal: trades of the two most active wallets", "33", TIMING, f"{a}/by_group/G1", "n")
    f(e4n, "trading seen, no proposal: trades of the other leaders", "115", TIMING, f"{a}/by_group/G2", "n")
    f(e4n, "those 115 trades: archived-price", "+5.22%", TIMING, f"{a}/G2/returns_stub/mean_pct", "signed")
    f(e4n, "those 115 trades: floor", "+2.48%", TIMING, f"{a}/G2/returns_floor/mean_pct", "signed")
    f(e4n, "those 115 trades: leaders' own fills", "+6.94%", TIMING, f"{a}/G2/returns_leader/mean_pct", "signed")
    other = f"{a}/G2/usable_books"
    f(e4n, "those 115 trades: usable books", "63", TIMING, f"{other}/n", "n")
    f(e4n, "those books: archived-price", "+1.41%", TIMING, f"{other}/returns_stub/mean_pct", "signed")
    f(e4n, "those books: floor", "+0.79%", TIMING, f"{other}/returns_floor/mean_pct", "signed")
    f(e4n, "those books: book price", "+0.99%", TIMING, f"{other}/returns_book/mean_pct", "signed")
    ix.add(e4n, "two most active wallets: trades with a proposal before t_p (1,288 of 1,329)", "96.9%", TIMING,
           "`/public_status/group/G1/proposal_before_entry` / sum of `/public_status/group/G1/*`",
           lambda d: (lambda g: g["proposal_before_entry"] / sum(g.values()))(d[TIMING]["public_status"]["group"]["G1"]),
           "share")
    ix.add(e4n, "two most active wallets: median time from the outcome proposal to t_p", "1.5 hours", TIMING,
           "minus `/t_prop_minus_t_p_hours/G1/median` (the proposal came first)",
           lambda d: f"{-d[TIMING]['t_prop_minus_t_p_hours']['G1']['median']:.1f} hours", None)
    phase = "/exploratory_proposal_phase/before_leader_buy"
    f(e4n, "trades whose proposal came before the leader's own purchase", "1,274", TIMING,
      f"{phase}/n", "n")
    f(e4n, "of these, trades of the two most active wallets", "1,264", TIMING, f"{phase}/by_group/G1", "n")
    e5 = "Table E.5"
    for scope, label, shown in (("all_wallets", "all wallets", ("102,067,102", "10.4%", "29.8%", "3,221,532", "97.9%")),
                                ("published_top_ten", "baseline top-ten wallets", ("1,520,831", "2.4%", "72.9%", "4,551", "100.0%"))):
        f(e5, f"captures, {label}: scored position-date pairs", shown[0], CAPTURE, f"/{scope}/totals/pairs", "n")
        f(e5, f"captures, {label}: share in an earlier capture", shown[1], CAPTURE, f"/{scope}/totals/share_seen_before", "share")
        f(e5, f"captures, {label}: share equal within 1e-6", shown[2], CAPTURE, f"/{scope}/totals/share_equal_among_seen", "share")
        after = f"/{scope}/exploratory_difference_bands/capture_after_settlement"
        ix.add(e5, f"captures after settlement, {label}: pairs", shown[3], CAPTURE, f"sum of `{after}/*`",
               lambda d, s=scope: sum(d[CAPTURE][s]["exploratory_difference_bands"]["capture_after_settlement"].values()), "n")
        ix.add(e5, f"captures after settlement, {label}: equal to four decimals", shown[4], CAPTURE,
               f"(`equal_1e-6` + `within_0.01_cent`) / all, in `{after}`",
               lambda d, s=scope: (lambda b: (b.get("equal_1e-6", 0) + b.get("within_0.01_cent", 0)) / sum(b.values()))(
                   d[CAPTURE][s]["exploratory_difference_bands"]["capture_after_settlement"]), "share")
    for source, label, shown in ((TAKER, "rebuilt scores (taker buys)", ("0.340", "0.250", "1,217", "1,184", "+20.61%", "-1.76%")),
                                 (ALLLEGS, "rebuilt scores (all fill legs)", ("0.645", "0.538", "1,417", "1,391", "+20.75%", "-1.01%")),
                                 (V2RUN, "policy on v2 inputs", ("0.815", "0.667", "1,410", "1,394", "+21.27%", "-0.68%"))):
        f(e5, f"{label}: mean daily top-ten Jaccard", shown[0], source, "/daily_top_ten_jaccard/mean", "f3")
        f(e5, f"{label}: minimum daily Jaccard", shown[1], source, "/daily_top_ten_jaccard/minimum", "f3")
        f(e5, f"{label}: accepted trades", shown[2], source, "/accepted_follows/new", "n")
        f(e5, f"{label}: accepted trades also in baseline", shown[3], source, "/accepted_follows/both", "n")
        f(e5, f"{label}: archived-price mean", shown[4], source, "/stub/mean_pct", "signed")
        f(e5, f"{label}: floor mean", shown[5], source, "/floor/mean_pct", "signed")
    f(e5, "v1 and v2 trades: wallets compared", "1,052", KEYS, "/compared_wallets", "n")
    f(e5, "v1 and v2 trades: BUY trades in both on the v1 dates", "8,421,306", KEYS, "/trade_keys_on_v1_dates/both", "n")
    f(e5, "v1 and v2 scoring fields: complete wallets", "1,049", BANDS, "/groups/complete/wallets", "n")
    f(e5, "scoring fields: scored positions in both", "2,752,577", BANDS, "/groups/complete/bands/both", "n")
    ix.add(e5, "average price equal within 1e-6", "24.5%", BANDS, "`/groups/complete/bands/avgPrice_equal_1e-6` / `both`",
           lambda d: (lambda b: b["avgPrice_equal_1e-6"] / b["both"])(d[BANDS]["groups"]["complete"]["bands"]), "share")
    ix.add(e5, "average price within 1 cent", "88.5%", BANDS,
           "(`avgPrice_equal_1e-6` + `within_0.01_cent` + `within_0.05_cent` + `within_0.5_cent` + `within_1_cent`) / `both`",
           lambda d: (lambda b: sum(b.get(f"avgPrice_{k}", 0) for k in ("equal_1e-6", "within_0.01_cent", "within_0.05_cent",
                                                                       "within_0.5_cent", "within_1_cent")) / b["both"])(
               d[BANDS]["groups"]["complete"]["bands"]), "share")
    f(e5, "scored positions in v2 only", "1,325,408", BANDS, "/groups/complete/v2_only/n", "n")
    f(e5, "scored positions in v1 only", "56,379", BANDS, "/groups/complete/v1_only/n", "n")
    e5n = "Table E.5 note"
    for source, run, label, shown in ((LEADERS, "rebuild_taker", "taker rebuild", ("1,134", "1,217")),
                                      (LEADERS_ALL, "rebuild_all_legs", "all-legs rebuild", ("1,329", "1,417")),
                                      (LEADERS, "v2_inputs", "v2 inputs", ("1,329", "1,410"))):
        f(e5n, f"{label}: accepted trades from the two dominant wallets", shown[0], source, f"/runs/{run}/top_two_accepted", "n")
        f(e5n, f"{label}: accepted trades", shown[1], source, f"/runs/{run}/accepted", "n")
    f(e5n, "wallets that v1 marks incomplete", "3", BANDS, "/groups/incomplete/wallets", "n")
    ix.add(e5n, "v2-only positions that are losses", "61.6%", BANDS, "`/groups/complete/v2_only/lost` / `n`",
           lambda d: (lambda g: g["lost"] / g["n"])(d[BANDS]["groups"]["complete"]["v2_only"]), "share")
    ix.add(e5n, "v2-only positions settled but not yet redeemed", "24.0%", BANDS,
           "`/groups/complete/v2_only/status_REDEEMABLE` / `n`",
           lambda d: (lambda g: g["status_REDEEMABLE"] / g["n"])(d[BANDS]["groups"]["complete"]["v2_only"]), "share")
    ix.add(e5n, "mean Brier term of the v2-only positions", "0.127", BANDS, "`/groups/complete/v2_only/sum_brier` / `n`",
           lambda d: (lambda g: g["sum_brier"] / g["n"])(d[BANDS]["groups"]["complete"]["v2_only"]), "f3")
    ix.add(e5n, "mean Brier term of the positions in both", "0.135", BANDS, "`/groups/complete/both_v2_rows/sum_brier` / `n`",
           lambda d: (lambda g: g["sum_brier"] / g["n"])(d[BANDS]["groups"]["complete"]["both_v2_rows"]), "f3")
    f(e5n, "v2 inputs: days with the same top ten as baseline (13 of 60)", "13", V2RUN,
      "/daily_top_ten_jaccard/days_identical", "n")

    # Additional diagnostics derived from the same stored outputs
    r = "Supplementary diagnostics"
    ix.add(r, "average price of a $100 buy at or below m + c, share of all observed books (57 of 499)", "11.4%", BOOK,
           "`/R1@t_p/usable_all/share_p_book_le_stub` x `n` / observed books",
           lambda d: round(d[BOOK]["R1@t_p"]["usable_all"]["share_p_book_le_stub"] * d[BOOK]["R1@t_p"]["usable_all"]["n"])
           / observed(d[BOOK], "R1@t_p", "all"), "share", "response")
    ix.add(r, "usable books whose asks at or below m + c fill the full $100", "55 of the 132", BOOK,
           "`/R1@t_p/usable_all/share_full_100_le_stub` x `n` of `/R1@t_p/usable_all/n`",
           lambda d: (lambda c: f"{round(c['share_full_100_le_stub'] * c['n'])} of the {c['n']}")(
               d[BOOK]["R1@t_p"]["usable_all"]), None, "response_r2")
    ix.add(r, "usable books whose $100 average price is at or below m + c", "57 of the 132", BOOK,
           "`/R1@t_p/usable_all/share_p_book_le_stub` x `n` of `/R1@t_p/usable_all/n`",
           lambda d: (lambda c: f"{round(c['share_p_book_le_stub'] * c['n'])} of the {c['n']}")(
               d[BOOK]["R1@t_p"]["usable_all"]), None, "response_r2")
    ix.add(r, "usable books: book price below the archived-price return (pp)", "14.3", BOOK,
           "minus `/R1@t_p/usable_all/returns_book_minus_stub/mean_pct`",
           lambda d: f"{-get(d[BOOK], '/R1@t_p/usable_all/returns_book_minus_stub/mean_pct'):.1f}", None, "response")
    ix.add(r, "R3: book price above the floor (pp)", "0.84", BOOK, "`/R3@t_p/usable_all/returns_book_minus_floor/mean_pct`",
           lambda d: f"{get(d[BOOK], '/R3@t_p/usable_all/returns_book_minus_floor/mean_pct'):.2f}", None, "response")
    ix.add(r, "R3: book price below the archived-price return (pp)", "8.05", BOOK,
           "minus `/R3@t_p/usable_all/returns_book_minus_stub/mean_pct`",
           lambda d: f"{-get(d[BOOK], '/R3@t_p/usable_all/returns_book_minus_stub/mean_pct'):.2f}", None, "response")
    ix.add(r, "two dominant wallets: observed books", "426", BOOK, "sum of `/R1@t_p/status/G1/{empty_ask_side,thin,usable}`",
           lambda d: observed(d[BOOK], "R1@t_p", "G1"), "n", "response")
    ix.add(r, "two dominant wallets: average price of a $100 buy at or below m + c (9 of 426)", "2.1%", BOOK,
           "`/R1@t_p/usable_G1/share_p_book_le_stub` x `n` / observed books of G1",
           lambda d: round(d[BOOK]["R1@t_p"]["usable_G1"]["share_p_book_le_stub"] * d[BOOK]["R1@t_p"]["usable_G1"]["n"])
           / observed(d[BOOK], "R1@t_p", "G1"), "share", "response")
    ix.add(r, "other 13 leaders: usable books, of their trades", "69 of the 141", BOOK,
           "`/R1@t_p/usable_G2/n` of the sum of `/R1@t_p/status/G2/*`",
           lambda d: f"{d[BOOK]['R1@t_p']['usable_G2']['n']} of the {sum(d[BOOK]['R1@t_p']['status']['G2'].values()):,}",
           None, "response")
    for label, shown, path, fmt in (
            ("Days 1-150: followed leaders", "36", f"{p150}/leaders", "n"),
            ("historical: followed leaders", "149", f"{hist}/leaders", "n"),
            ("historical: effective number of leaders (G_HHI)", "38.55", f"{hist}/effective_hhi", "f2")):
        f(r, f"midrange rule, {label}", shown, MID, path, fmt, "response")
    ix.add(r, "World Cup collector: trades with no ask at t_p, of the trades that it covers", "18 of the 26", WC_AUDIT,
           f"`{wc}/aligned_follows` minus `{wc}/with_any_ask`, of `{wc}/aligned_follows`",
           lambda d: (lambda v: f"{v['aligned_follows'] - v['with_any_ask']} of the {v['aligned_follows']}")(
               get(d[WC_AUDIT], wc)), None, "response")

    # Related quantities from core backtest outputs
    v1 = "Related quantities from core backtest outputs"
    d150 = "/prospective_150_baseline_diagnostics/prospective_days_1_150"
    d61 = "/prospective_150_baseline_diagnostics/prospective_days_61_150/baseline"
    a60 = "/arms/prospective_days_1_60"
    floor150 = f"{d150}/floors/leader_fill_floor/summary"
    f(v1, "Section 2.2: Days 61-150 wallets that generated copies", "11", CASES, f"{d61}/leaders", "n")
    f(v1, "Section 2.2: Days 61-150 effective number of leaders (G_HHI)", "1.20", CASES, f"{d61}/effective_hhi", "f2")
    f(v1, "Section 4.1: Days 1-60 without the two most active wallets, return at the leaders' own fills", "+3.84%",
      PRIMARY, f"{a60}/leader_own_return_same_events/drop_top_two/mean_pct", "signed")
    f(v1, "Section 4.1: Days 1-60 leaders with a positive floored mean", "8", PRIMARY,
      f"{a60}/floors/leader_fill_floor/summary/positive_leaders", "n")
    f(v1, "Section 4.1: Days 1-60 leaders with a negative floored mean", "7", PRIMARY,
      f"{a60}/floors/leader_fill_floor/summary/negative_leaders", "n")
    f(v1, "Section 4.2: Days 1-150 share of follows from the two most active wallets", "91.50%", CASES,
      f"{d150}/baseline/top_2_share", "share2")
    f(v1, "Section 4.2: Days 1-150 leaders without those two", "17", CASES, f"{floor150}/drop_top_two/leaders", "n")
    f(v1, "Section 4.2: their floored mean", "-7.96%", CASES, f"{floor150}/drop_top_two/mean_pct", "signed")
    f(v1, "Section 4.2: their archived-price mean", "+4.17%", CASES, f"{d150}/baseline/drop_top_two/mean_pct", "signed")
    f(v1, "Section 4.2: Days 1-150 archived-price mean with the two wallets", "+15.52%", CASES, f"{d150}/baseline/mean_pct", "signed")
    f(v1, "Table 4 note: Days 1-150 trades without the two most active wallets", "276", CASES,
      f"{d150}/baseline/drop_top_two/n", "n")
    f(v1, "Table 4 note: their archived-price mean, 95% CI", "[-8.45, +16.80]", CASES, f"{d150}/baseline/drop_top_two/ci95", "ci")
    f(v1, "Table 4 note: their floored mean, 95% CI", "[-19.65, +3.73]", CASES, f"{floor150}/drop_top_two/ci95", "ci")
    p_text = lambda p: "p<0.001" if p < 0.001 else f"p={p:.3f}" if p < 0.01 else f"p={p:.2f}"
    for arm, arm_label in (("historical", "historical"), ("prospective_days_1_60", "Days 1-60")):
        for rule, rule_label, path, shown in (
                ("floor", "floored", f"/arms/{arm}/floors/leader_fill_floor/summary",
                 ("30", "65", "p<0.001") if arm == "historical" else ("8", "7", "p=1.00")),
                ("stub", "archived-price", f"/arms/{arm}/baseline",
                 ("32", "63", "p=0.002") if arm == "historical" else ("11", "4", "p=0.12"))):
            f(v1, f"Table 3 note: {arm_label}, leaders with a positive {rule_label} mean", shown[0], PRIMARY,
              f"{path}/positive_leaders", "n")
            f(v1, f"Table 3 note: {arm_label}, leaders with a negative {rule_label} mean", shown[1], PRIMARY,
              f"{path}/negative_leaders", "n")
            ix.add(v1, f"Table 3 note: {arm_label}, exact two-sided sign test across leaders, {rule_label}", shown[2],
                   PRIMARY, f"`{path}/leader_sign_test_p`",
                   lambda d, p=path: p_text(get(d[PRIMARY], p + "/leader_sign_test_p")), None)

    # Quantities that the text states in words; the value is the exact figure behind the words
    w = "Statements in words"
    gap = lambda c: c["returns_stub"]["n"] * (c["returns_stub"]["mean_pct"] - c["returns_floor"]["mean_pct"])
    subset = lambda d: d[TIMING]["a_open_and_no_proposal_before_entry"]
    records = lambda d: d[RECORDS]["records"] if isinstance(d[RECORDS], dict) else d[RECORDS]
    rule_gap = lambda d, s, v, k: get(d[s], f"/{v}/usable_all/returns_book_minus_{k}/mean_pct")

    def top_two_points(d):
        base, floor = get(d[PRIMARY], f"{a60}/baseline"), get(d[PRIMARY], f"{a60}/floors/leader_fill_floor/summary")
        pooled = base["mean_pct"] - floor["mean_pct"]
        rest = base["drop_top_two"]["mean_pct"] - floor["drop_top_two"]["mean_pct"]
        return f"{pooled - base['drop_top_two']['n'] * rest / base['n']:.2f} of {pooled:.2f}"
    statements = (
        ("Abstract: Days 1-60 archived-price mean over the leaders' own mean ('about three times')", "2.98", PRIMARY,
         f"`{a60}/baseline/mean_pct` / `{a60}/leader_own_return_same_events/mean_pct`",
         lambda d: get(d[PRIMARY], f"{a60}/baseline/mean_pct") / get(d[PRIMARY], f"{a60}/leader_own_return_same_events/mean_pct"),
         "f2"),
        ("Abstract: Days 1-60 trades of the two most active wallets ('most copied trades')", "90.41%", CASES,
         "`/prospective_150_baseline_diagnostics/prospective_days_1_60_expansion_store/baseline/top_2_share`",
         lambda d: get(d[CASES], "/prospective_150_baseline_diagnostics/prospective_days_1_60_expansion_store/baseline/top_2_share"),
         "share2"),
        ("Abstract: purchases of the two most active wallets made after an outcome proposal ('they mainly bought ... "
         "after an outcome had been proposed'; 1,264 of 1,329)", "95.1%", TIMING,
         "`/exploratory_proposal_phase/before_leader_buy/by_group/G1` / sum of `/public_status/group/G1/*`",
         lambda d: d[TIMING]["exploratory_proposal_phase"]["before_leader_buy"]["by_group"]["G1"]
         / sum(d[TIMING]["public_status"]["group"]["G1"].values()), "share"),
        ("Abstract: mean purchase price of the two most active wallets ('near-certain contracts')", "0.976", RECORDS,
         "mean of `leader_price` over `records` with `group` G1",
         lambda d: (lambda xs: sum(xs) / len(xs))([r["leader_price"] for r in records(d) if r["group"] == "G1"]), "f3"),
        ("Abstract and Section 6: trades with a timely book that offered a $100 purchase ('Only 132 of these trades'; "
         "132 of 1,470)",
         "9.0%", BOOK,
         f"`/R1@t_p/usable_all/n` / `/n` of `{TIMING}`", lambda d: d[BOOK]["R1@t_p"]["usable_all"]["n"] / d[TIMING]["n"],
         "share"),
        ("Abstract, Introduction, Section 3, and Conclusion: book price minus the floor on the usable books ('about "
         "the floored return')", "-0.56 pp", BOOK,
         "`/R1@t_p/usable_all/returns_book_minus_floor/mean_pct`",
         lambda d: get(d[BOOK], "/R1@t_p/usable_all/returns_book_minus_floor/mean_pct"), "pp"),
        ("Abstract, Introduction, and Conclusion: book price minus the archived-price return on the usable books "
         "('not the archived-price return')", "-14.26 pp", BOOK,
         "`/R1@t_p/usable_all/returns_book_minus_stub/mean_pct`",
         lambda d: get(d[BOOK], "/R1@t_p/usable_all/returns_book_minus_stub/mean_pct"), "pp"),
        ("Section 6: observed books without $100 offered that show no ask ('most other observed books showed no ask'; "
         "354 of 367)", "96.5%", BOOK, "`/R1@t_p/status/all/empty_ask_side` / (observed books - `usable`)",
         lambda d: d[BOOK]["R1@t_p"]["status"]["all"]["empty_ask_side"]
         / (observed(d[BOOK], "R1@t_p", "all") - d[BOOK]["R1@t_p"]["status"]["all"]["usable"]), "share"),
        ("Section 3: return at the other buyers' average price minus the floor, all trades without a usable book, "
         "taker legs ('prices that give about the floored return')", "+0.09 pp", BUYERS,
         "`/no_usable_book:all/W1:taker_only/vwap_returns/mean_pct` - `floor_returns_same_trades/mean_pct`",
         lambda d: (lambda c: c["vwap_returns"]["mean_pct"] - c["floor_returns_same_trades"]["mean_pct"])(
             d[BUYERS]["no_usable_book:all"]["W1:taker_only"]), "pp"),
        ("Section 4.2: share of the Days 1-150 baseline archived-price mean that midrange scoring removes ('most of "
         "the archived-price gain'; +0.80% against +15.52%)", "94.8%", MID,
         f"1 - `/arms/prospective150/midrange_brier/stub_mean_pct` / `{d150}/baseline/mean_pct` of `{CASES}`",
         lambda d: 1 - d[MID]["arms"]["prospective150"]["midrange_brier"]["stub_mean_pct"]
         / get(d[CASES], f"{d150}/baseline/mean_pct"), "share"),
        ("Table E.2 note: median of the $100 book price minus m + c on the R1 usable books ('about half a cent'; "
         "cents)", "0.47", BOOK, "`/R1@t_p/usable_all/median_p_book_minus_stub_cents`",
         lambda d: get(d[BOOK], "/R1@t_p/usable_all/median_p_book_minus_stub_cents"), "f2"),
        ("Section 2.1: daily snapshots between settlement and T_d that equal the scored price to four decimals "
         "('nearly always match')", "97.9%", CAPTURE, "(`equal_1e-6` + `within_0.01_cent`) / all, in "
         "`/all_wallets/exploratory_difference_bands/capture_after_settlement`",
         lambda d: (lambda b: (b.get("equal_1e-6", 0) + b.get("within_0.01_cent", 0)) / sum(b.values()))(
             d[CAPTURE]["all_wallets"]["exploratory_difference_bands"]["capture_after_settlement"]), "share"),
        ("Section 2.1: archived-price minus floor of the taker and all-legs rebuilds against the baseline run "
         "('keep ... the price-rule gap'; pp)", "22.37 and 21.75 (baseline 21.11)", TAKER,
         f"`/stub/mean_pct` - `/floor/mean_pct` of `{TAKER}` and `{ALLLEGS}`; baseline from `{PRIMARY}`",
         lambda d: "{:.2f} and {:.2f} (baseline {:.2f})".format(
             *(d[s]["stub"]["mean_pct"] - d[s]["floor"]["mean_pct"] for s in (TAKER, ALLLEGS)),
             get(d[PRIMARY], f"{a60}/baseline/mean_pct") - get(d[PRIMARY], f"{a60}/floors/leader_fill_floor/summary/mean_pct")),
         None),
        ("Section 3: condition records that fail reference checks ('about 2%'; 18,539 of 993,381)", "1.9%", CONDITION,
         "`/unusable_records` / `/records`", lambda d: d[CONDITION]["unusable_records"] / d[CONDITION]["records"], "share"),
        ("Table 2 note: days on which wallet-close re-ranking changes the top-ten set or order ('most days')", "47 of 60",
         WALLET_CLOCK, "`/days_with_changed_top10_order_or_set` of `/n_days`",
         lambda d: f"{d[WALLET_CLOCK]['days_with_changed_top10_order_or_set']} of {d[WALLET_CLOCK]['n_days']}", None),
        ("Section 3: Days 1-60 trades that settle within one hour of t_p ('two-thirds')", "66.5%", PRIMARY,
         f"`{a60}/by_holding_time/0/pct_of_follows`", lambda d: get(d[PRIMARY], f"{a60}/by_holding_time/0/pct_of_follows"), "pct"),
        ("Section 3: of those, trades that pay out ('nearly all')", "99.1%", PRIMARY,
         f"`{a60}/by_holding_time/0/pct_paying_out`", lambda d: get(d[PRIMARY], f"{a60}/by_holding_time/0/pct_paying_out"), "pct"),
        ("Section 3: of the books with no ask, books of the two most active wallets ('nearly all'; 351 of 354)", "99.2%", BOOK,
         "`/R1@t_p/status/G1/empty_ask_side` / `/R1@t_p/status/all/empty_ask_side`",
         lambda d: d[BOOK]["R1@t_p"]["status"]["G1"]["empty_ask_side"] / d[BOOK]["R1@t_p"]["status"]["all"]["empty_ask_side"],
         "share"),
        ("Section 3: observed books with snapshots up to six hours old (R6), against 30 minutes (R1) ('more books')",
         "1,100 against 499", BOOK6, "observed books of `/R6@t_p/status/all` against those of `/R1@t_p/status/all` in "
         f"`{BOOK}`", lambda d: f"{observed(d[BOOK6], 'R6@t_p', 'all'):,} against {observed(d[BOOK], 'R1@t_p', 'all')}", None),
        ("Section 3 and Table E.4 note: share of the archived-price minus floor gap on the 148 entries from the two "
         "most active wallets ('most of that gap')", "82.9%", TIMING,
         "`n` x (archived - floor) of `/a_open_and_no_proposal_before_entry/G1`, over the same for `/all`",
         lambda d: gap(subset(d)["G1"]) / gap(subset(d)["all"]), "share"),
        ("Table 3 note: Days 1-60 intervals clustered by condition and by entry week ('the same conclusions'; Online "
         "Supplement Table S7)", "floor [-2.12, +0.96] and [-2.95, +1.79]; archived [+18.03, +23.02] and [+8.27, +32.78]",
         PRIMARY, f"`{a60}/alternative_clustering/{{condition,entry_week}}/{{leader_fill_floor,baseline}}/ci95`",
         lambda d: "floor {} and {}; archived {} and {}".format(*(
             FORMATS["ci"](get(d[PRIMARY], f"{a60}/alternative_clustering/{unit}/{rule}/ci95"))
             for rule in ("leader_fill_floor", "baseline") for unit in ("condition", "entry_week"))), None),
        ("Section 4.1: points of the Days 1-60 gap between the price rules from the two most active wallets ('about 20 "
         "of the 21 percentage points')", "20.19 of 21.11", PRIMARY,
         f"pooled gap minus (`{a60}/baseline/drop_top_two/n` / `n`) x the gap without the two wallets",
         top_two_points, None),
        ("Section 4.1: share of the historical floored mean from prices below $0.01 ('more than half')", "57.3%", PRIMARY,
         "`/arms/historical/boundary_price_contribution/leader_fill_floor/below_0_01/contribution_to_full_mean_pp` / "
         "`/arms/historical/floors/leader_fill_floor/summary/mean_pct`",
         lambda d: get(d[PRIMARY], "/arms/historical/boundary_price_contribution/leader_fill_floor/below_0_01/"
                                   "contribution_to_full_mean_pp")
         / get(d[PRIMARY], "/arms/historical/floors/leader_fill_floor/summary/mean_pct"), "share"),
        ("Section 4.2: Days 1-150 leaders with a negative floored mean ('most of its leaders lose')", "14 of 19", CASES,
         "`/cases/793/floors/leader_fill_floor/summary/negative_leaders` of `leaders`",
         lambda d: (lambda s: f"{s['negative_leaders']} of {s['leaders']}")(
             get(d[CASES], "/cases/793/floors/leader_fill_floor/summary")), None),
        ("Table E.1 note: World Cup trades on which the collector and the archive agree ('they agree')", "4 of 4",
         WORLD_CUP, "`/R1@t_p/counts/both_no_ask` + `best_ask_equal`, of `both_observed`",
         lambda d: (lambda c: f"{c['both_no_ask'] + c['best_ask_equal']} of {c['both_observed']}")(
             d[WORLD_CUP]["R1@t_p"]["counts"]), None),
        ("Table E.5 note: v2-only positions held by the 50 wallets with the most, over all compared wallets ('about 50 "
         "very active wallets')", "94.6%", KEYS, "top 50 of `/per_wallet/*/scored_positions/v2_only` / their sum",
         lambda d: (lambda v: sum(v[:50]) / sum(v))(sorted((row["scored_positions"].get("v2_only", 0)
                                                           for row in d[KEYS]["per_wallet"]), reverse=True)), "share"),
        ("Table E.2: other rules under which the book price is closer to the floor than to the archived price "
         "(R1 at t + Delta, R2-R6)", "6 of 6", BOOK, "|`returns_book_minus_floor`| < |`returns_book_minus_stub`| for "
         f"R1 at t + Delta, R2, R3, and R4 in `{BOOK}` and R5 and R6 in `{BOOK6}`",
         lambda d: "{} of 6".format(sum(abs(rule_gap(d, s, v, "floor")) < abs(rule_gap(d, s, v, "stub")) for s, v in (
             (BOOK, "R1@t_plus_delta"), (BOOK, "R2@t_p"), (BOOK, "R3@t_p"), (BOOK, "R4@t_p"),
             (BOOK6, "R5@t_p"), (BOOK6, "R6@t_p")))), None))
    for quantity, shown, source, field, value, fmt in statements:
        ix.add(w, quantity, shown, source, field, value, fmt, "results")
    out = ix.entries
    for entry in out:
        if not callable(entry["value"]):
            raise ValueError(f"entry without a value function: {entry['quantity']}")
    return out


def render_value(entry: dict, docs: dict) -> str:
    value = entry["value"](docs)
    if entry["fmt"] is None:
        return value if isinstance(value, str) else ("Twenty" if value == 20 else str(value))
    return FORMATS[entry["fmt"]](value)


def check() -> list[str]:
    names = {entry["source"] for entry in entries()}
    docs = {name: load(name) for name in names}
    texts = {key: path.read_text(encoding="utf-8") for key, path in DOCUMENTS.items() if path.is_file()}
    failures = []
    for entry in entries():
        got = render_value(entry, docs)
        if got != entry["shown"]:
            failures.append(f"{entry['item']} / {entry['quantity']}: index shows {entry['shown']}, output gives {got}")
        where = entry["where"] if entry["where"] in DOCUMENTS else None
        if where in texts and entry["shown"] not in texts[where].replace("\\$", "$"):
            failures.append(f"{entry['item']} / {entry['quantity']}: {entry['shown']} not found in the {where}")
    return failures


def outputs_table() -> list[str]:
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    lines = ["| runner step | recomputes | from |", "|---|---|---|"]
    for step, spec in contract["steps"].items():
        reads = [f"[`{c}/`](DATA_DICTIONARY.md#{c})" for c in spec["components"]]
        if spec.get("v1_roles"):
            reads.append("Archive 1")
        if spec["after"]:
            reads.append("outputs of " + ", ".join(f"`{s}`" for s in spec["after"]))
        outputs = ", ".join(f"[`{output}`]({REF_LINK}/{output})" for output in spec["outputs"])
        lines.append(f"| `{step}` | {outputs} | {', '.join(reads)} |")
    return lines


def source_link(source: str) -> str:
    """A Markdown link from the repository root; sources outside the Part 2 folder show their full path."""
    path = posixpath.normpath(f"{REF_LINK}/{source}")
    shown = source if not source.startswith("../") else path
    return f"[`{shown}`]({path})"


def cell(text: str) -> str:
    """Escape the pipes of a table cell; GitHub splits cells at every unescaped pipe, even in code."""
    return text.replace("|", "\\|")


HEADING = "## Part 2: Order-Book, Oracle-Timing, Midrange, and API Checks"


def write_section(path: Path, heading: str, section: str) -> None:
    """Replace the section of ``path`` that starts at the line ``heading`` and runs to the end.

    A new file gets the section alone; an existing file without that heading is left unchanged.
    """
    if path.exists():
        text = path.read_text(encoding="utf-8")
        match = re.search(rf"^{re.escape(heading)}$", text, re.M)
        if not match:
            raise SystemExit(f"{path} has no line {heading!r}; nothing was written")
        section = text[:match.start()] + section
    path.write_text(section, encoding="utf-8", newline="\n")


def render() -> str:
    rows = entries()
    sections: dict[str, dict[str, list[dict]]] = {}
    for entry in rows:
        sections.setdefault(entry["item"], {}).setdefault(entry["source"], []).append(entry)
    lines = [
        HEADING,
        "",
        "One row for each number of Appendix E, the midrange row of Table 4, and the related text of Sections 2-6:",
        "the number as printed, what it measures, and the field (or the formula over stored fields) that holds it",
        "in the file named in the table header (in a file column where a section draws on many files). The files",
        f"are the reference outputs in [`{REF_LINK}/`]({REF_LINK}/); a longer path names a Part 1 output. After",
        "the sections of the article come supplementary diagnostics, related Part 1 quantities, and the exact",
        "values behind statements in words such as \"most\" or \"nearly all\".",
        "",
        f"`python tools/frl_r1_results_index.py --check` recomputes all {len(rows)} rows from these files in a few",
        "seconds. Shares are percentages, returns are mean percentages, `pp` is a difference in percentage points,",
        "and intervals are 95% confidence intervals clustered by leader. A proposal is an outcome proposal of the",
        "UMA optimistic oracle on Polygon. In field names, `stub` is the archived-price rule and `floor` the",
        "leader-price floor; `R1@t_p` is book rule R1 at the price time t_p (`t_plus_delta`: at the target entry",
        "time t + Delta); `G1` is the two most active wallets, and `G2` is the other 13 leaders.",
        "",
        "### Which runner step recomputes each output",
        "",
        "Each step of `tools/reproduce_frl_r1.py` reads the folders of Archive 2 named below (see the",
        "[data dictionary](DATA_DICTIONARY.md#archive-2-order-book-oracle-timing-midrange-and-api-checks)).",
        "",
        *outputs_table(),
        "",
        "The `world_cup` step also reads the summary of the World Cup order-book audit,",
        "[`analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json`]"
        "(analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json); Archive 2 holds the same",
        "file in `world_cup/`.",
    ]
    for item, by_source in sections.items():
        lines += ["", f"### {item}"]
        if len(by_source) > 4:
            # Many sources with a row or two each read better as one table in the order of the article.
            lines += ["", "| value | quantity | file | field |", "|---|---|---|---|"]
            lines += [f"| {cell(entry['shown'])} | {cell(entry['quantity'])} | {source_link(entry['source'])} | "
                      f"{cell(entry['field'])} |" for entry in rows if entry["item"] == item]
            continue
        for source, group in by_source.items():
            lines += ["", f"| value | quantity | field in {source_link(source)} |", "|---|---|---|"]
            lines += [f"| {cell(entry['shown'])} | {cell(entry['quantity'])} | {cell(entry['field'])} |"
                      for entry in group]
    lines += ["", "### Not package outputs", "",
              "- The 30-minute limit of rule R1 (Appendix E: 99% of the gaps between two snapshots of a token were",
              "  shorter than 28 minutes) was calibrated on one hour before Day 1 (2026-05-15T12), read before any",
              "  trade of the study: the 99th percentile of the gap between two book snapshots of the same token was",
              "  1,672 s. That hour is not in the data archive, so no run recomputes the stored reading,",
              f"  [`calibration_probe_2026-05-15T12.json`]({REF_LINK}/calibration_probe_2026-05-15T12.json), which is",
              "  the source of its row under Appendix E text.",
              "- The rule parameters (the snapshot ages of rules R1-R6: 30 minutes, 60 s, 300 s, two hours, and six",
              "  hours; the \\$100 purchase; the five-minute window for other buyers) are set in",
              "  `analysis/studies/d1_rebuild/frl_r1_book_check.py` (`RULES`, `EXTRA_RULES`, `STAKE`) and",
              "  `analysis/studies/d1_rebuild/frl_r1_other_buyers.py` (`WINDOWS`).", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", type=Path)
    args = parser.parse_args(argv)
    failures = check()
    for failure in failures:
        print("FAIL", failure)
    if args.write:
        write_section(args.write, HEADING, render())
        print(f"wrote {args.write} ({len(entries())} values)")
    print(f"{len(entries())} values checked; {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
