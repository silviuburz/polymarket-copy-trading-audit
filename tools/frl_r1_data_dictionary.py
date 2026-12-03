"""Render Archive 2 of DATA_DICTIONARY.md: the folders, files, fields, and provenance of polymarket-copy-trading-r1-data.zip.

The provenance part of each folder comes from tools/frl_r1_provenance.json, the same records
that the builder writes into input_manifest.json. Those records are frozen with the archive (its
manifest holds their SHA-256), so PUBLIC_PHRASES and PUBLIC_FIELDS adjust only the published
wording: the records name internal planning documents that are not part of this release. With
``--manifest``, the overview table gives the file count and size of each folder of a built bundle,
and each script says whether it equals the code that ran. Row and call counts stay in the
manifest. ``--write`` replaces only the Archive 2 section of an existing file.

    python tools/frl_r1_data_dictionary.py --manifest BUNDLE/input_manifest.json --write DATA_DICTIONARY.md
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from frl_r1_results_index import write_section

TOOLS = Path(__file__).resolve().parent
PROVENANCE = TOOLS / "frl_r1_provenance.json"
CONTRACT = TOOLS / "frl_r1_reproduction_contract.json"
ZIP_NAME = "polymarket-copy-trading-r1-data.zip"
FOLDER_NAME = "polymarket-copy-trading-r1-data"
HEADING = "## Archive 2: Order-Book, Oracle-Timing, Midrange, and API Checks"

FILES = {
    "inputs": [
        ("complete_wallets_ledger.json.gz", "Days 1-60 follow ledger from the core archive (`follow_ledger`). Keys `params`, "
         "`run_id`, `resolution_diagnostics`, `trades` (1,476 rows). Row fields include `leader_wallet` (pseudonym "
         "`wallet-...`), `conditionId`, `outcome_side`, `trade_ts`, `entry_ts`, `oracle_price_ts` ($t_p$), "
         "`leader_price`, `follower_mid_price` ($m$), `outcome` (payout of the traded side), `resolution_ts`, "
         "`price_source`. Times are UTC seconds; prices are USDC per share."),
        ("candidate_clock_evidence_20261025.json.gz", "Candidate-clock evidence from the core archive (`candidate_evidence`); "
         "`load_follows` reads the token of each (condition, outcome side) from it."),
    ],
    "order_book": [
        ("pmxt_v2_SHA256SUMS.txt", "The PMXT archive's published SHA-256 list as downloaded on 2026-12-02 "
         "(`pmxt_sha256sums`). One line per hour file: digest and name."),
        ("extract_30min/manifest.jsonl, extract_6h/manifest.jsonl", "One JSON line per hour (`book_manifest_30min`, "
         "`book_manifest_6h`): `hour` (UTC, `YYYY-MM-DDTHH`), `url`, `http_status`, `bytes`, `sha256_computed`, "
         "`sha256_published`, `status` (`ok`, `missing_hour`), `markets_requested`, `markets_found`, `per_market` "
         "(rows by event type), `rows_kept`, `seconds`."),
        ("extract_30min/rows/<hour>.parquet, extract_6h/rows/<hour>.parquet", "PMXT v2 rows of the target markets of that "
         "hour. Columns: `market_id` (lower-case condition id, added), then the PMXT columns `timestamp_received` and "
         "`timestamp` (UTC), `market` (bytes), `event_type` (`book`, `price_change`, `last_trade_price`, "
         "`tick_size_change`), `asset_id` (token id), `bids` and `asks` (JSON `[[price, size], ...]` of a `book` "
         "snapshot), `price`, `size`, `side` (of a level update or print), `best_bid`, `best_ask`, `fee_rate_bps`, "
         "`transaction_hash`, `old_tick_size`, `new_tick_size`, and `file_row_number` (row in the hour file)."),
    ],
    "market_trades": [
        ("markets/<conditionId>.json.gz", "One market's Data API v2 trade feed: `all_legs` and `taker_only` (lists of "
         "trade rows), `all_legs_meta` and `taker_only_meta` (query filters, pages, rows, `complete`), `conditionId`, "
         "`fetched_utc`. Row fields: `proxyWallet`, `side`, `asset`, `conditionId`, `size` (shares), `price` "
         "(USDC per share), `timestamp` (UTC seconds), `transactionHash`, `outcome`, `outcomeIndex`."),
    ],
    "oracle": [
        ("frl_r1_uma_proposals.json", "Per condition (`conditions/<conditionId>`): `group` (`uma` or `neg_risk`), "
         "`linked`, `n_proposals`, `n_too_early`, `payout` (`index0`, `index1`, `split`), `request_ids`, "
         "`earliest` and `earliest_with_outcome` (`block`, `block_ts`, `request_timestamp`, `expiration_timestamp`, "
         "`transaction_hash`, `price`), and for Neg Risk markets the operator `reports`. Top level: `rpc`, `blocks`, "
         "`contracts`, `event_topics`, `proposal_logs_scanned`, `rpc_calls` (`uma_proposals`)."),
        ("frl_r1_condition_resolutions_onchain.json", "Per condition: `block_number`, `log_index`, `oracle`, "
         "`payout_numerators`, `question_id`, `transaction_hash` of its ConditionResolution event "
         "(`condition_resolutions`)."),
    ],
    "captures": [
        ("ranking_times.json", "`ranking_times`: the 60 ranking times $T_d$ of Days 1-60 (UTC seconds)."),
        ("scoring_rows.parquet", "Every scoring row of the complete wallets of the frozen v1 store, in store order: "
         "`resolution_ts` (UTC seconds), `unit` (wallet index of this file), `brier` (squared price gap), "
         "`position_key` (64-bit BLAKE2b of wallet, condition, token), `average_price` (scored price, USDC per share)."),
        ("captured_prices.parquet", "Every capture of a scored position: `position_key`, `captured_at` (UTC seconds), "
         "`avg_price` (captured average price; four decimals). Grouped by key, in capture order."),
        ("archives.json", "Names of the 62 archives read."),
    ],
    "v1_v2": [
        ("wallets.json", "Per compared wallet (`index` 1-1,052, sorted by address; addresses are not given): `complete` "
         "(v1 flag), `v1_buy_keys` and `v2_buy_keys` (BUY trade keys on the v1 dates), `v1_keys_sha256` and "
         "`v2_keys_sha256` (SHA-256 of the sorted key list), near-match counts, and `v2_scored_rows_by_status`."),
        ("scored_positions.parquet", "One row per (wallet, condition, token) on a condition that settled in the scoring "
         "window, in either source, ordered by wallet index: `wallet_index`; for `v1` and `v2`: `_present`, `_avg_price`, "
         "`_total_bought` (shares), `_realized_pnl` (USDC), `_outcome`, `_payout` (on-chain payout of that side); and "
         "`v2_status` (`CLOSED`, `REDEEMABLE`)."),
        ("raw_files.json", "Per wallet index: SHA-256 of the v1 history file and of the v2 trade and position files."),
    ],
    "reruns": [
        ("<name>/index.json, scores.jsonl.gz, buys.jsonl.gz, calendar.jsonl.gz, trades.jsonl.gz, supported_slots.jsonl.gz, "
         "quotes.jsonl.gz", "The first-release fact layout of Archive 1 above, Section 9, "
         "for one rerun (`v2_inputs`, `rebuild_taker`, `rebuild_all_legs`). `index.json` lists the wallets as "
         "`[unit, address]` pairs, the window, and the strict-clock normalization fingerprints. `quotes.jsonl.gz`: "
         "`[asset, condition_id, target, secondary, status, observation]`, where `secondary` is 1 when the secondary "
         "price history was allowed and `observation` holds the observed time `t`, price `p`, and `source`."),
        ("<name>/store_build.json", "Record of the store build (wallet sources, counts, overlay); provenance only."),
    ],
    "midrange": [
        ("<arm>/index.json", "For arm `historical`, `prospective60`, or `prospective150`: the first-release index it adds "
         "to (with its SHA-256) and the names of the files below."),
        ("<arm>/average_prices.jsonl.gz", "`[resolution_id, average_price]` for every score row of the first-release "
         "facts of the arm, in their order; `null` where the economics companion has no price."),
        ("<arm>/supported_slots.jsonl.gz, <arm>/trades.jsonl.gz", "The unit-days that only the midrange rule selects "
         "(`[day, unit]`) and their buy trades (first-release trade columns)."),
        ("<arm>/quotes.jsonl.gz", "The quote lookups of the midrange run (first-release quote columns)."),
    ],
    "book_validation": [
        ("hours/<hour>.parquet", "For each drawn hour and the six hours before it: `asset_id`, `timestamp_received`, "
         "`event_type`, `bids`, `asks`, `price`, `size`, `side`, in the order of the hour file. `bids` and `asks` are "
         "empty except for sampled assets."),
        ("raw_hours.json", "URL, size, and SHA-256 of each hour file read (`validation_raw_hours`)."),
    ],
    "receipts": [
        ("rpc_replies.json", "`replies`: `method`, `params`, and `result` of each JSON-RPC call; `rpc`, `recorded_utc` "
         "(`receipt_rpc_replies`)."),
    ],
    "world_cup": [
        ("l2_entry_book_audit_20261130_follows.json.gz", "206 audit rows (`world_cup_rows`): `target`, `rule`, `lag_s`, "
         "`leader_wallet` (pseudonym), `conditionId`, `outcome_side`, `trade_ts`, `mid`, `leader_price`, `payout`, "
         "`best_ask`, `best_bid`, and the audit's own fill fields."),
        ("l2_entry_book_audit_20261130.json", "The audit summary: design, inputs, corpus listing, and funnel."),
    ],
    "logs": [
        ("*.log", "Collection run logs, unchanged (UTC times)."),
    ],
}

TITLES = {
    "inputs": "Frozen inputs from the core archive", "order_book": "PMXT order-book rows",
    "market_trades": "Market trade feeds", "oracle": "UMA proposals and on-chain settlements",
    "captures": "Snapshot check facts", "v1_v2": "Data API v1 and v2 facts", "reruns": "Policy reruns",
    "midrange": "Midrange rule", "book_validation": "Rebuild-accuracy hours", "receipts": "Receipt check",
    "world_cup": "World Cup cross-check", "logs": "Collection logs",
}
# A rule is shown only where it adds to the folder description and its paper items.
SHOW_RULE = {"inputs", "midrange"}
# Folders with these terms only are covered by the licence sentence above the folder table.
DEFAULT_TERMS = {"Derived data of this study, CC BY 4.0 (LICENSE-data).", "CC BY 4.0 (LICENSE-data)."}

# Published wording for the frozen records: exact phrases (each must still occur) and whole fields.
PUBLIC_PHRASES = (
    ("First release frl-v1 of this study:", "Core archive `frl-v1`:"),
    ("original_candidate_facts.json.gz in the frl-v1 data ZIP", "original_candidate_facts.json.gz in the `frl-v1` data ZIP"),
    ("that every revision check uses", "used across the Part 2 checks"),
    ("Frozen before the first submission", "Frozen in `frl-v1`"),
    ("These are the frozen first-release files themselves; the revision scripts",
     "These are the frozen `frl-v1` files themselves; the Part 2 scripts"),
    ("of the first release (frl-v1), byte-identical to the files that the revision scripts pin by SHA-256",
     "from the core archive (`frl-v1`), byte-identical to the files pinned by SHA-256 in the Part 2 scripts"),
    ("(extract_6h, amendment A7)", "(extract_6h)"),
    ("(rules R5-R6, amendment A7)", "(rules R5-R6)"),
    (" (deviation D2)", ""),
    ("event store of the first submission", "event store of the core backtest"),
    ("wallet histories of the first submission", "wallet histories of the core backtest"),
    ("Event stores built by the revision scripts with the published ingestion code",
     "Event stores built by the Part 2 scripts with the core ingestion code"),
    ("; the all-legs pull is amendment A9", ""),
    ("that the published engine built", "that the core engine built"),
    ("the frozen caches; amendment A5)", "the frozen caches)"),
    ("(frl_r1_midrange.py, amendment A5)", "(frl_r1_midrange.py)"),
    ("(pre-specification Section 2.9: three from", "(three from"),
    ("The pre-specified World Cup order-book audit", "The World Cup order-book audit"),
    ("that the receipt check of Section 3.2 read", "that the receipt check of the Table E.3 note read"),
    ("for the cross-check of Section 2.10", "for the cross-check of the Table E.1 note"),
    ("the published Brier case", "the baseline Brier case"),
)
PUBLIC_FIELDS = {
    ("inputs", "rule_set"): "Core backtest protocol (four-clock admissibility and exact-token matching).",
    ("inputs", "paper_items"): "All Part 2 checks (the 1,470 Days 1-60 copied trades).",
    ("market_trades", "paper_items"): "Section 3; Table E.3 (other buyers' purchases after the target delay) and "
                                      "Table E.4 (later trades).",
    ("oracle", "paper_items"): "Section 3; Table E.4 (the first outcome proposal of each condition, read on-chain).",
    ("captures", "paper_items"): "Section 2.1; Table E.5, the four snapshot rows.",
    ("v1_v2", "paper_items"): "Section 2.2; Table E.5, the two Data API rows.",
    ("reruns", "paper_items"): "Sections 2.1 and 2.2; Table E.5, rebuild and v2 rows.",
    ("midrange", "rule_set"): "Midrange Brier rule of Table 4: only positions with average price in [0.15, 0.85] are "
                              "scored and counted; the lookback, minimum history, delay, premium, and follow cap match "
                              "the baseline.",
    ("book_validation", "paper_items"): "Appendix E: rebuild accuracy (six hours outside Days 1-60, drawn with a "
                                        "fixed seed).",
    ("receipts", "paper_items"): "Table E.3 note (the feed's buyer legs agree with their on-chain receipts).",
    ("world_cup", "paper_items"): "Table E.1 note (World Cup order-book collector cross-check).",
}
HISTORY = re.compile(r"pre-?specif|\bamendments?\b|\bdeviation D\d|first submission|\brevision|\breferee|\breviewer|"
                     r"\bresponse, Comment|^\| Paper items \| Response", re.I | re.M)


def public(text: str, used: set[int]) -> str:
    for number, (old, new) in enumerate(PUBLIC_PHRASES):
        if old in text:
            text = text.replace(old, new)
            used.add(number)
    return text


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def size(n: int) -> str:
    if n >= 10e6:
        return f"{n / 1e6:,.0f} MB"
    if n >= 1e6:
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1e3:,.0f} kB"


def code_state(item: dict) -> str:
    """How the released copy of a collecting script compares with the code that ran on the collection machine."""
    if item["identical"]:
        return "identical to the code that ran"
    changed = item.get("collection_lines_changed_or_removed") or 0
    return (f"adds {item.get('release_added_lines')} lines to the code that ran and changes "
            + (f"{changed} of its lines" if changed else "none of its lines"))


def render(manifest_path: Path | None) -> str:
    provenance = json.loads(PROVENANCE.read_text(encoding="utf-8"))["folders"]
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path else None
    built = manifest["provenance"] if manifest else {}
    used: set[int] = set()
    for text in [*strings(provenance), *(spec["scope"] for spec in contract["components"].values())]:
        public(text, used)
    unused = [old for number, (old, _) in enumerate(PUBLIC_PHRASES) if number not in used]
    stale = [key for key in PUBLIC_FIELDS if not provenance.get(key[0], {}).get(key[1])]
    if unused or stale:
        raise ValueError(f"the published wording no longer matches the frozen records: {unused or stale}")

    def shown(folder: str, key: str) -> str:
        return PUBLIC_FIELDS.get((folder, key)) or public(provenance[folder][key], set())

    lines = [
        HEADING,
        "",
        f"Archive 2, `{ZIP_NAME}` (release `frl-r1`), holds the frozen inputs of Part 2: the order-book,",
        "oracle-timing, midrange, and API checks. Some Part 2 steps also read Archive 1, which the records below",
        "call the first release (`frl-v1`). Each folder below lists its files and fields, and then where its data came",
        "from: the source, the query, the collection time, the scripts and exact commands that collected the data,",
        "and the run logs.",
        "",
    ]
    if manifest:
        lines += [
            f"The ZIP extracts `{FOLDER_NAME}/` ({manifest['input_file_count']:,} files, "
            f"{manifest['input_total_bytes'] / 1e9:.2f} GB). Its `input_manifest.json` also holds the records below,",
            "with the row and call counts of each folder, in machine-readable form. `raw_sources.json` lists the raw",
            "files that are not redistributed, and `source_lineage.json` every file that the builder read, each with",
            "its size and SHA-256.",
            "",
        ]
    lines += ["The data of a folder are derived data of this study under [CC BY 4.0](LICENSE-data) unless the",
              "folder gives other terms.", ""]
    lines += ["| folder | contents | files | size | read by runner steps |", "|---|---|---:|---:|---|"]
    for folder in [*contract["components"], "logs"]:
        steps = [name for name, step in contract["steps"].items() if folder in step["components"]]
        facts = built.get(folder, {}).get("fact_files")
        files, total = (f"{facts['files']:,}", size(facts["bytes"])) if facts else ("-", "-")
        lines.append(f"| [`{folder}/`](#{folder}) | {TITLES[folder]} | {files} | {total} | "
                     f"{', '.join(f'`{s}`' for s in steps) or '-'} |")
    for folder in [*contract["components"], "logs"]:
        record = provenance[folder]
        lines += ["", f'<a id="{folder}"></a>', "", f"### `{folder}/`: {TITLES[folder]}", ""]
        if folder in contract["components"]:
            lines += [public(contract["components"][folder]["scope"], set()), ""]
        lines += ["| file | contents |", "|---|---|"]
        lines += [f"| `{name}` | {text} |" for name, text in FILES[folder]]
        lines += ["", "Where the data came from:", ""]
        for key, label in (("origin", "Source"), ("query", "Query"), ("scope", "Scope"),
                           ("collected_utc", "Collected (UTC)")):
            if record.get(key) and record[key] != "None.":
                lines.append(f"- **{label}:** {shown(folder, key)}")
        if folder in SHOW_RULE:
            lines.append(f"- **Rule:** {shown(folder, 'rule_set')}")
        states = {item["script"]: code_state(item) for item in built.get(folder, {}).get("collector", [])
                  if item.get("collection_machine_sha256")}
        scripts = list(dict.fromkeys(item["script"] for item in record.get("collector", [])))
        if scripts:
            lines.append(f"- **{'Script' if len(scripts) == 1 else 'Scripts'}:** " + "; ".join(
                f"`{script}`" + (f" ({states[script]})" if script in states else "") for script in scripts))
            commands = [f"`{item['command']}`" if item["command"].startswith("python") else item["command"]
                        for item in record["collector"]]
            lines += ([f"- **Command:** {commands[0]}"] if len(commands) == 1
                      else ["- **Commands:**", *(f"  - {command}" for command in commands)])
        if record.get("run_logs"):
            lines.append(f"- **Run logs:** {', '.join(f'`{log}`' for log in record['run_logs'])}")
        for key, label in (("raw_files", "Raw files"), ("terms", "Terms")):
            if record.get(key) and record[key] != "None." and record[key] not in DEFAULT_TERMS:
                lines.append(f"- **{label}:** {shown(folder, key)}")
        lines.append(f"- **Used for:** {shown(folder, 'paper_items')}")
    lines.append("")
    text = "\n".join(lines)
    if HISTORY.search(text):
        raise ValueError(f"Archive 2 names an internal planning document: {HISTORY.search(text).group(0)!r}")
    return text


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, help="input_manifest.json of a built bundle")
    parser.add_argument("--write", type=Path, required=True)
    args = parser.parse_args(argv)
    write_section(args.write, HEADING, render(args.manifest))
    print(f"wrote {args.write}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
