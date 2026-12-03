# Data Dictionary

This file describes every input file of the two data archives: what each file
holds, the units of its fields, and where its data came from. The
[README](README.md) explains how to download the archives and run the
analysis; the [results index](RESULTS_INDEX.md) shows where each reported
number comes from.

| archive | release | read by | holds |
|---|---|---|---|
| [Archive 1](#archive-1-core-backtest-and-sensitivity-grid): `polymarket-copy-trading-data.zip` | `frl-v1` | Parts 1 and 2 | 67 files (1.04 GB): the frozen trades, prices, settlements, scores, and daily rankings of the core backtest and its sensitivity grid |
| [Archive 2](#archive-2-order-book-oracle-timing-midrange-and-api-checks): `polymarket-copy-trading-r1-data.zip` | `frl-r1` | Part 2 | 3,833 files in 12 folders (1.04 GB): order-book rows, market trade feeds, oracle events, and the facts of the other Part 2 checks |

Each archive extracts one folder with an `input_manifest.json`, which gives the
path, size, SHA-256, and role of every file. Both runs check every file against
it before they start, so keep the files, their names, and their row order
unchanged. The [run contract](tools/copy_trading_reproduction_contract.json)
also defines the column orders, schemas, units, and fixed parameters of
Archive 1 in machine-readable form.

Derived data and this documentation are licensed
[CC BY 4.0](LICENSE-data); third-party source records keep their source terms.

## Terms

- **CLOB**: the central limit order book in which Polymarket matches orders.
- **Data API (v1 and v2) and Gamma API**: Polymarket's public APIs for wallet
  trades and positions (v1 closed in November 2026) and for market data.
- **PMXT**: a public archive of Polymarket order-book messages, one file per
  hour.
- **CTF**: the Conditional Token Framework contract, which holds and settles
  the outcome tokens on Polygon.
- **UMA**: the Universal Market Access optimistic oracle, which proposes the
  outcome of each market.
- **RPC**: a remote procedure call that reads a Polygon node.
- **USDC**: USD Coin, a US dollar stablecoin.

## Units and identifiers

| quantity | unit | notes |
|---|---|---|
| Times (`*_ts`, `ts`, `timestamp`, `start`, `end`) | Unix seconds, UTC | The runs check the order of the scoring, trade, entry, quote, and settlement times |
| Days (`day`, `utc_day`) | UTC day number, `floor(ts / 86400)`, or `YYYY-MM-DD` where noted | Daily ranking cutoffs and study windows |
| Prices (`leader_price`, `follower_mid_price`, `avg_price`, `price`) | USDC per binary outcome share, from 0 to 1 | Archive 1 keeps the API's average-position prices outside [0, 1] in `scoring/` for the sensitivity check |
| Payouts (`outcome`, `binary_payout`, `payout`) | USDC per share at settlement: 0 or 1 | For the exact token traded |
| Sizes (`size`) | Shares of an outcome token | |
| Cost and profit (`cost`, `pnl`, `stake`) | USDC | The simulated copier buys $100 at the observed price plus a $0.01 premium |
| Brier terms (`brier`, `squared_price_gap`) | `(avg_price - payout)^2` | Lower values mean better calibration |
| Returns and differences | Percent; differences in percentage points (pp) | The runs compute them; the `follow_facts` inputs may not store them |
| Wallets (`leader_wallet`, `wallet`, `unit`) | A wallet address, a pseudonym `wallet-` plus 24 hex digits, or an integer index within a study arm | The reference outputs in `analysis/metrics_v2/` use pseudonyms; input files keep public addresses where a run needs them |
| Markets and tokens (`conditionId`, `condition_id`, `asset`) | Condition ID (`0x` plus 64 hex digits) and token ID | Identifiers of the Polygon CTF contract |

---

## Archive 1: Core Backtest and Sensitivity Grid

`polymarket-copy-trading-data.zip` extracts `polymarket-copy-trading-data/`:
the `input_manifest.json` and 67 data files (1,039,932,690 bytes). The code in
`analysis/clients/` and `analysis/collectors/` collected the source records
from the public Polymarket Data API, Gamma API, and CLOB price histories and
from Polygon RPC, and normalized them into these files.

### 1. Manifest and lineage (`input_manifest.json` and 7 files)

- `input_manifest.json`: `schema_version`, `bundle_format`
  (`copy-trading-normalized-facts-v1`), `contract_sha256`,
  `available_components`, and the `path`, `bytes`, `sha256`, `role`, and
  `schema` of all 67 files.
- `source_lineage.json`, `upstream_input_manifest.json`,
  `upstream_source_lineage.json`, `lineage/input_manifest_*.json`,
  `lineage/source_lineage_*.json`, and `lineage/fragments/*.json` (7 files):
  SHA-256 records that link each normalized file to the collected files that
  it came from. The runs do not read them.

### 2. Study declarations (`declarations/`, 3 files)

- `declarations/study_protocol.json` (role `study_protocol`): the design and
  the locked wallet universe, set before the study window: the 90-day
  lookback, at least 10 resolved positions, the daily top 10, the 3,600 s
  target delay, the $0.01 premium, the $100 stake, and the Days 1-60 calendar.
- `declarations/capture_metadata.json` (role `capture_metadata`): the date of
  the leaderboard snapshot (2026-05-02), its structure (40 PnL lists by
  category and period), and the number of unique addresses (1,054).
- `declarations/entity_exclusions.json` (role `entity_exclusions`): the 2
  Polymarket protocol and exchange contracts excluded before the ranking.

### 3. Baseline accepted-event facts (`primary/`, 4 JSON files, schema `follow_facts`)

- `primary/historical.json` (role `follows_historical`, 3,815 rows)
- `primary/prospective.json` (role `follows_prospective`, Days 1-60, 1,476 rows)
- `primary/random_complete.json` (role `follows_random_complete`, 2,311 rows)
- `primary/random_all.json` (role `follows_random_all`, 1,448 rows)

Top-level keys: `schema_version`, `window` (`start_ts` and `end_ts`, UTC
seconds), and `rows`. The inputs may not hold derived fields
(`follower_return_pct`, `follower_pnl`, `follower_fill_price`, `trade_brier`);
the runs compute them. Row fields:

- `trade_ts` (integer, UTC seconds): the leader's purchase time, $t$.
- `entry_ts` (integer, UTC seconds): the copier's target entry time,
  $t + \Delta$.
- `oracle_price_ts` (integer, UTC seconds): $t_p$, the time of the first
  public price of the exact token at or after `entry_ts`.
- `leader_wallet` (string): the leader or random-pool wallet.
- `conditionId` (string): the Polymarket condition.
- `outcome_side` (string): the outcome bought (for example `"Yes"`, `"No"`, or
  a named outcome).
- `leader_price` (float, USDC per share): the leader's purchase price.
- `follower_mid_price` (float, USDC per share): $m$, the public price of the
  exact token at `oracle_price_ts`.
- `price_source` (string): where that price came from (`direct_history` or
  `clob_fallback`).
- `outcome` (float, 0.0 or 1.0 USDC per share): the payout of the token bought.
- `resolution_ts` (integer, UTC seconds): $t_r$, the settlement time of the
  condition.

### 4. Endpoint accounting (`accounting/`, 1 JSON file)

- `accounting/endpoint_components.json` (role `accounting_endpoint_facts`):
  wallet and condition counts by API endpoint, from which the runs check the
  accounting identities of Section 3 and Supplement S6.

### 5. Scoring inputs (`scoring/`, 2 gzipped JSON files)

- `scoring/scoring_source_inputs_historical_20261024.json.gz` (role
  `scoring_historical`)
- `scoring/scoring_source_inputs_prospective_20261024.json.gz` (role
  `scoring_prospective`)

The resolved positions of each wallet, in order: `wallet`, `resolution_ts`
(UTC seconds), the raw `avg_price` (USDC per share, including negative values
outside [0, 1]), and `binary_payout` (0 or 1). The runs recompute the Brier
rankings from them three ways: raw, clipped to [0, 1], and without the prices
outside [0, 1] (Appendix A, Table S8).

### 6. Candidates and settlement clocks (`candidate/` and `clocks/`, 10 files)

- `candidate/original_candidate_facts.json.gz` (role `candidate_facts`): all
  14,400 purchases by selected wallets in Days 1-60, with the trade time, the
  common settlement time, the wallet-close time, the follow-cap key, and the
  cached quotes.
- `clocks/a1_quote_updates.jsonl.gz` (role `clock_backfill_quotes`, schema
  `clock_backfill_quotes_v1`): every quote before settlement (`sequence`,
  `store_event_id`, `event_key_sha256`, `quote`) for the candidates outside the
  first quote cache (Section 3, Table 2).
- `clocks/a2_index.json` (role `wallet_clock_inputs`, schema
  `wallet_clock_inputs_v1`) and its 7 files:
  - `clocks/a2_units.json`: `unit`, `wallet_tie_key`
  - `clocks/a2_common_scores.jsonl.gz` and `clocks/a2_wallet_scores.jsonl.gz`:
    `[timestamp, unit, squared_price_gap]`
  - `clocks/a2_calendar.jsonl.gz`: `[utc_day, ranking_ts]`
  - `clocks/a2_supported_slots.jsonl.gz`: `[utc_day, unit]`
  - `clocks/a2_trade_union.jsonl.gz`: `[event_id, trade_ts, ranking_ts, unit,
    asset, conditionId, outcome_side, store_status, common_res_ts,
    wallet_close_ts, outcome]`
  - `clocks/a2_policy_quote_calls.jsonl.gz`: `policy`, `ordinal`, `event_id`,
    `asset`, `conditionId`, `target`, and `quote` with status `available`,
    `no_observation`, or `unavailable`

### 7. Split-half persistence (`persistence/`, 2 gzipped JSON-lines files, schema `mapped_positions`)

- `persistence/leaderboard.jsonl.gz` (role `persistence_leaderboard`)
- `persistence/random.jsonl.gz` (role `persistence_random`)

Each line is `{"wallet": <id>, "positions": [[resolution_ts, avg_price,
binary_payout], ...]}`, with `null` for unmapped positions (Section 4.1,
Table S2, Figures 3 and S1).

### 8. Daily leaderboard churn (`churn/`, 1 gzipped JSON file)

- `churn/daily_ranks.json.gz` (role `daily_rank_facts`): the daily rank
  vectors and their prefix-quality flags for the 166 days of the prospective
  ranking series, from which the runs compute the Jaccard overlap of the top
  10 at lags of 1, 7, 14, and 30 days and the leader spell lengths (Section
  4.2, Table S9).

### 9. Sensitivity grid and 150-day windows (`expansion/`, 22 files, schema `expansion`)

Three arm folders, `expansion/historical/`, `expansion/prospective60/` (Days
1-60), and `expansion/prospective150/` (Days 1-150), each with `index.json`
and six gzipped JSON-lines tables, and `expansion/recorded_quote_failures.jsonl.gz`
(role `frozen_quote_failures`). Columns of the tables:

- `scores.jsonl.gz`: `[resolution_id, unit, ts, brier, won, legacy_roi, pnl,
  cost]` (`won` is 0 or 1; `legacy_roi` is a ratio; `pnl` and `cost` are USDC).
- `trades.jsonl.gz`: `[event_id, unit, ts, day, asset, condition_id, label,
  side, leader_price, size, resolution_status, resolution_ts, payout,
  clock_source]`.
- `quotes.jsonl.gz`: `[asset, condition_id, target, secondary, status,
  observation]` (`target` is the target time; `secondary` is 1 when the
  secondary price history was allowed and 0 otherwise; `status` is
  `"available"` or `"empty"`; `observation` holds the observed time and price).
- `buys.jsonl.gz`: `[unit, timestamps]` (the purchase times of each unit, for
  the recent-activity filters).
- `supported_slots.jsonl.gz`: `[day, unit]`.
- `calendar.jsonl.gz`: `[day, first_processed_trade_ts]` (the daily ranking
  cutoff).

### 10. Source, chain, candidate, and delay audits (`source_audits/`, 15 files)

- `source_audits/condition_fields.jsonl.gz` (role `audit_conditions`, 993,381
  rows): `[condition_id, resolution_ts, outcomes, outcomes_by_index,
  stored_exclusion_reason, clock_source]` (Section 3, Supplement S6).
- `source_audits/raw_reference_panel.json.gz` (role `audit_reference_panel`,
  100 events) and `source_audits/raw_reference_full_panel.json.gz` (role
  `audit_reference_full_panel`, the 1,470 direct-history events of Days 1-60):
  joined `panel_event`, `ledger`, `raw_trades`, `closed_positions`,
  `reference`, and `quote` records (Section 3, Appendix A).
- `source_audits/chain_sample.json` (role `audit_chain_sample`, 15 trades),
  `source_audits/chain_rpc.jsonl.gz` (role `audit_chain_rpc`),
  `source_audits/candidate_chain_sample.json` (role
  `audit_candidate_chain_sample`, 30 conditions), and
  `source_audits/candidate_chain_rpc.jsonl.gz` (role
  `audit_candidate_chain_rpc`): the fixed on-chain samples and the cached
  Polygon RPC replies (`eth_getTransactionReceipt`, `eth_getBlockByNumber`,
  `eth_getLogs`) that check them (Section 3, Appendix A).
- `source_audits/historical_candidate_index.json` (role
  `audit_candidate_historical`), `historical_trades.jsonl.gz`,
  `historical_scores.jsonl.gz`, `prospective_candidate_index.json` (role
  `audit_candidate_prospective`), `prospective_trades.jsonl.gz`, and
  `prospective_scores.jsonl.gz`: the full trade and score records of the
  included wallets, used to reconcile the first-exit candidate accounting
  (22,204 historical and 14,400 Days 1-60 purchases by selected wallets;
  Appendix A, Supplement S5).
- `source_audits/delay_accepted_observations.json.gz` (role
  `audit_delay_observations`) and
  `source_audits/delay_one_minute_remaining_lookups.json.gz` (role
  `audit_delay_one_minute_lookups`): the quotes of the exact token at target
  delays of 1, 5, 15, 30, and 60 minutes (Section 4.1, Appendix C).

---

## Archive 2: Order-Book, Oracle-Timing, Midrange, and API Checks

Archive 2, `polymarket-copy-trading-r1-data.zip` (release `frl-r1`), holds the frozen inputs of Part 2: the order-book,
oracle-timing, midrange, and API checks. Some Part 2 steps also read Archive 1, which the records below
call the first release (`frl-v1`). Each folder below lists its files and fields, and then where its data came
from: the source, the query, the collection time, the scripts and exact commands that collected the data,
and the run logs.

The ZIP extracts `polymarket-copy-trading-r1-data/` (3,833 files, 1.04 GB). Its `input_manifest.json` also holds the records below,
with the row and call counts of each folder, in machine-readable form. `raw_sources.json` lists the raw
files that are not redistributed, and `source_lineage.json` every file that the builder read, each with
its size and SHA-256.

The data of a folder are derived data of this study under [CC BY 4.0](LICENSE-data) unless the
folder gives other terms.

| folder | contents | files | size | read by runner steps |
|---|---|---:|---:|---|
| [`inputs/`](#inputs) | Frozen inputs from the core archive | 2 | 2.8 MB | `ledger_numbers`, `book_records`, `midpoint`, `other_buyers`, `entry_timing`, `receipts` |
| [`order_book/`](#order_book) | PMXT order-book rows | 2,260 | 235 MB | `book_records`, `midpoint`, `validation` |
| [`market_trades/`](#market_trades) | Market trade feeds | 1,457 | 103 MB | `other_buyers`, `entry_timing`, `receipts` |
| [`oracle/`](#oracle) | UMA proposals and on-chain settlements | 2 | 1.9 MB | `entry_timing` |
| [`captures/`](#captures) | Snapshot check facts | 6 | 64 MB | `captures` |
| [`v1_v2/`](#v1_v2) | Data API v1 and v2 facts | 5 | 113 MB | `v1v2` |
| [`reruns/`](#reruns) | Policy reruns | 26 | 280 MB | `reruns` |
| [`midrange/`](#midrange) | Midrange rule | 17 | 56 MB | `midrange` |
| [`book_validation/`](#book_validation) | Rebuild-accuracy hours | 45 | 178 MB | `validation` |
| [`receipts/`](#receipts) | Receipt check | 3 | 549 kB | `receipts` |
| [`world_cup/`](#world_cup) | World Cup cross-check | 4 | 16 kB | `world_cup` |
| [`logs/`](#logs) | Collection logs | 4 | 433 kB | - |

<a id="inputs"></a>

### `inputs/`: Frozen inputs from the core archive

The frozen Days 1-60 follow ledger and candidate-clock evidence from the core archive (`frl-v1`), byte-identical to the files pinned by SHA-256 in the Part 2 scripts.

| file | contents |
|---|---|
| `complete_wallets_ledger.json.gz` | Days 1-60 follow ledger from the core archive (`follow_ledger`). Keys `params`, `run_id`, `resolution_diagnostics`, `trades` (1,476 rows). Row fields include `leader_wallet` (pseudonym `wallet-...`), `conditionId`, `outcome_side`, `trade_ts`, `entry_ts`, `oracle_price_ts` ($t_p$), `leader_price`, `follower_mid_price` ($m$), `outcome` (payout of the traded side), `resolution_ts`, `price_source`. Times are UTC seconds; prices are USDC per share. |
| `candidate_clock_evidence_20261025.json.gz` | Candidate-clock evidence from the core archive (`candidate_evidence`); `load_follows` reads the token of each (condition, outcome side) from it. |

Where the data came from:

- **Source:** Core archive `frl-v1`: the frozen Days 1-60 follow ledger (checked in at analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz) and the candidate-clock evidence (analysis/metrics_v2/candidate_clock_20261025/candidate_clock_evidence_20261025.json.gz; also candidate/original_candidate_facts.json.gz in the `frl-v1` data ZIP).
- **Query:** None. Byte-identical copies.
- **Scope:** 1,476 ledger rows; analysis.studies.d1_rebuild.l2_entry_book_audit.load_follows joins them to the evidence and keeps the 1,470 direct follows used across the Part 2 checks.
- **Collected (UTC):** Frozen in `frl-v1` (2026-10-25 evidence; 2026-11 ledger). Not recollected.
- **Rule:** Core backtest protocol (four-clock admissibility and exact-token matching).
- **Raw files:** These are the frozen `frl-v1` files themselves; the Part 2 scripts stop if their SHA-256 differs (LEDGER_SHA256, EVIDENCE_SHA256 in frl_r1_book_extract.py).
- **Used for:** All Part 2 checks (the 1,470 Days 1-60 copied trades).

<a id="order_book"></a>

### `order_book/`: PMXT order-book rows

PMXT v2 order-book rows of the target markets in the hours around each of the 1,470 copied trades: the 30-minute extraction (rules R1-R4) and the 6-hour extraction (rules R5-R6), with their hour manifests and the archive's published SHA-256 list.

| file | contents |
|---|---|
| `pmxt_v2_SHA256SUMS.txt` | The PMXT archive's published SHA-256 list as downloaded on 2026-12-02 (`pmxt_sha256sums`). One line per hour file: digest and name. |
| `extract_30min/manifest.jsonl, extract_6h/manifest.jsonl` | One JSON line per hour (`book_manifest_30min`, `book_manifest_6h`): `hour` (UTC, `YYYY-MM-DDTHH`), `url`, `http_status`, `bytes`, `sha256_computed`, `sha256_published`, `status` (`ok`, `missing_hour`), `markets_requested`, `markets_found`, `per_market` (rows by event type), `rows_kept`, `seconds`. |
| `extract_30min/rows/<hour>.parquet, extract_6h/rows/<hour>.parquet` | PMXT v2 rows of the target markets of that hour. Columns: `market_id` (lower-case condition id, added), then the PMXT columns `timestamp_received` and `timestamp` (UTC), `market` (bytes), `event_type` (`book`, `price_change`, `last_trade_price`, `tick_size_change`), `asset_id` (token id), `bids` and `asks` (JSON `[[price, size], ...]` of a `book` snapshot), `price`, `size`, `side` (of a level update or print), `best_bid`, `best_ask`, `fee_rate_bps`, `transaction_hash`, `old_tick_size`, `new_tick_size`, and `file_row_number` (row in the hour file). |

Where the data came from:

- **Source:** PMXT v2 archive of Polymarket CLOB order-book messages (one Parquet file per UTC hour), downloaded from the Pendulum Flow mirror https://dl.pendulumflow.com/pmxt/v2/polymarket_orderbook_<hour>.parquet.
- **Query:** For each of the 1,470 trades, every UTC hour that overlaps [min(t_p, t+Delta) - lookback, max(t_p, t+Delta) + 15 min], with lookback 30 minutes (extract_30min) or 6 hours (extract_6h). From each hour, every row of the target markets of that hour (both tokens, every event type: book, price_change, last_trade_price, tick_size_change). Each hour file was checked against the archive's published SHA-256 list before use and was deleted after the rows were kept.
- **Scope:** Target markets: the 1,457 conditions of the 1,470 trades. Hour status per manifest line: ok, missing_hour (HTTP 404), or not_in_checksum_list (not used).
- **Collected (UTC):** extract_30min: 2026-12-02 12:35:38 to 14:45:24. extract_6h: 2026-12-02 15:32:13 to 18:48:00.
- **Script:** `analysis/studies/d1_rebuild/frl_r1_book_extract.py` (identical to the code that ran)
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_book_extract --ledger inputs/complete_wallets_ledger.json.gz --evidence inputs/candidate_clock_evidence_20261025.json.gz --sums book_check/pmxt_v2_SHA256SUMS.txt --out book_check/extract`
  - `python -m analysis.studies.d1_rebuild.frl_r1_book_extract --ledger inputs/complete_wallets_ledger.json.gz --evidence inputs/candidate_clock_evidence_20261025.json.gz --sums book_check/pmxt_v2_SHA256SUMS.txt --lookback-minutes 360 --out book_check/extract_6h`
- **Run logs:** `logs/order_book_extract_30min.log`, `logs/order_book_extract_6h.log`
- **Raw files:** Each hour manifest line (manifest.jsonl) gives the hour file's URL, size, computed SHA-256, and published SHA-256; raw_sources.json repeats them. The hour files themselves (about 200 MB each) are not redistributed. In this folder, book_check/extract is order_book/extract_30min and book_check/extract_6h is order_book/extract_6h.
- **Terms:** PMXT data, CC BY 4.0, credited to PMXT and mirrored unmodified by Pendulum Flow; only the rows of the target markets are redistributed.
- **Used for:** Section 3; Tables E.1 and E.2; Appendix E (archived-price check).

<a id="market_trades"></a>

### `market_trades/`: Market trade feeds

The Data API v2 trade feed of each of the 1,457 markets of the copied trades, saved twice per market: all fill legs and taker legs only.

| file | contents |
|---|---|
| `markets/<conditionId>.json.gz` | One market's Data API v2 trade feed: `all_legs` and `taker_only` (lists of trade rows), `all_legs_meta` and `taker_only_meta` (query filters, pages, rows, `complete`), `conditionId`, `fetched_utc`. Row fields: `proxyWallet`, `side`, `asset`, `conditionId`, `size` (shares), `price` (USDC per share), `timestamp` (UTC seconds), `transactionHash`, `outcome`, `outcomeIndex`. |

Where the data came from:

- **Source:** Polymarket Data API v2 trade feed (analysis/clients/data_api_v2.py, DataAPIv2.trades), by market.
- **Query:** For each market: condition=<conditionId>, start=0, end=2000000000, no side filter, every page; once with taker_only=false (all fill legs) and once with taker_only=true (taker legs only). The market feed ignores server time bounds, so each feed is paged in full.
- **Scope:** The 1,457 markets of the 1,470 trades; one file per market, markets/<conditionId>.json.gz, with keys all_legs, all_legs_meta, taker_only, taker_only_meta, conditionId, fetched_utc.
- **Collected (UTC):** 2026-12-02 12:56:47 to 13:40:50 (7,528 API calls).
- **Script:** `analysis/studies/d1_rebuild/frl_r1_market_trades.py` (identical to the code that ran)
- **Command:** `python -m analysis.studies.d1_rebuild.frl_r1_market_trades --ledger inputs/complete_wallets_ledger.json.gz --evidence inputs/candidate_clock_evidence_20261025.json.gz --out market_trades`
- **Run logs:** `logs/market_trades.log`
- **Raw files:** The saved feeds are the raw API responses (rows as returned, sorted keys); nothing was dropped.
- **Terms:** Polymarket public API data, redistributed for research verification; not relicensed.
- **Used for:** Section 3; Table E.3 (other buyers' purchases after the target delay) and Table E.4 (later trades).

<a id="oracle"></a>

### `oracle/`: UMA proposals and on-chain settlements

Decoded Polygon events of the 1,457 conditions: UMA outcome proposals (with their transaction hashes) and the on-chain settlements of the Conditional Tokens contract.

| file | contents |
|---|---|
| `frl_r1_uma_proposals.json` | Per condition (`conditions/<conditionId>`): `group` (`uma` or `neg_risk`), `linked`, `n_proposals`, `n_too_early`, `payout` (`index0`, `index1`, `split`), `request_ids`, `earliest` and `earliest_with_outcome` (`block`, `block_ts`, `request_timestamp`, `expiration_timestamp`, `transaction_hash`, `price`), and for Neg Risk markets the operator `reports`. Top level: `rpc`, `blocks`, `contracts`, `event_topics`, `proposal_logs_scanned`, `rpc_calls` (`uma_proposals`). |
| `frl_r1_condition_resolutions_onchain.json` | Per condition: `block_number`, `log_index`, `oracle`, `payout_numerators`, `question_id`, `transaction_hash` of its ConditionResolution event (`condition_resolutions`). |

Where the data came from:

- **Source:** Polygon PoS event logs read through the public RPC https://polygon.gateway.tenderly.co.
- **Query:** frl_r1_condition_resolutions_onchain.json: ConditionResolution logs of the Conditional Tokens contract 0x4D97DCd97eC945f40cF65F87097ACe5EA0476045 for the 1,457 conditions (analysis/clients/polygon_resolution.py). frl_r1_uma_proposals.json: for each condition, the UMA ProposePrice logs linked to it through the UMA CTF adapter 0x65070be91477460d8a7aeeb94ef92fe056c2f2a7 or, for Neg Risk markets, through the NegRiskAdapter 0xd91e80cf2e7be2e162c6513ced06f1dd0da35296, its operators, and their QuestionReported logs; blocks from 30 days before the earliest settlement to the latest settlement, in chunks of 50,000 blocks.
- **Scope:** The 1,457 conditions of the 1,470 trades. Each decoded event keeps its block, block time, and transaction hash, so any record can be checked on a public Polygon explorer.
- **Collected (UTC):** frl_r1_condition_resolutions_onchain.json: 2026-12-02, before the scan. frl_r1_uma_proposals.json: 2026-12-02 15:59:18 to 16:08:34.
- **Scripts:** `analysis/clients/polygon_resolution.py` (identical to the code that ran); `analysis/studies/d1_rebuild/frl_r1_entry_timing.py` (adds 46 lines to the code that ran and changes none of its lines)
- **Commands:**
  - ConditionResolution logs for the 1,457 conditions (see the file's source field)
  - `python -m analysis.studies.d1_rebuild.frl_r1_entry_timing scan --census entry_timing/frl_r1_condition_resolutions_onchain.json --out entry_timing/frl_r1_uma_proposals.json`
- **Run logs:** `logs/uma_proposals_scan.log`
- **Raw files:** Public chain data. The decoded fields come from the logs; the transaction hash of each event is kept.
- **Terms:** Public blockchain data.
- **Used for:** Section 3; Table E.4 (the first outcome proposal of each condition, read on-chain).

<a id="captures"></a>

### `captures/`: Snapshot check facts

Capture check facts: the 60 Days 1-60 ranking times; every scoring row of the frozen v1 store (settlement time, wallet unit, Brier term, position key, scored average price); and every average price of a scored position in the 62 daily /positions capture archives (position key, capture time, price). Position keys are 64-bit BLAKE2b digests of wallet, condition, and token.

| file | contents |
|---|---|
| `ranking_times.json` | `ranking_times`: the 60 ranking times $T_d$ of Days 1-60 (UTC seconds). |
| `scoring_rows.parquet` | Every scoring row of the complete wallets of the frozen v1 store, in store order: `resolution_ts` (UTC seconds), `unit` (wallet index of this file), `brier` (squared price gap), `position_key` (64-bit BLAKE2b of wallet, condition, token), `average_price` (scored price, USDC per share). |
| `captured_prices.parquet` | Every capture of a scored position: `position_key`, `captured_at` (UTC seconds), `avg_price` (captured average price; four decimals). Grouped by key, in capture order. |
| `archives.json` | Names of the 62 archives read. |

Where the data came from:

- **Source:** (1) The frozen Days 1-60 event store of the core backtest (oos_event_store_60d_v1.sqlite, built from the Data API v1 wallet histories) and its economics companion (prospective_economics.sqlite: the average price of each scoring row). (2) The daily captures of the Data API v1 /positions endpoint for the study wallets, taken at the time by the study's capture job (daily_oos_capture.py) and kept as one archive per day (oos-capture-archive/<date>.tar.xz).
- **Query:** Every scoring row of the complete wallets (resolution_events joined to source_wallets and score_economics). From each archive dated from the first capture (2026-05-07) to the last ranking day (2026-07-21), every captured position whose (wallet, condition, token) key is scored in a Days 1-60 lookback window, with the capture time and the captured average price (avgPrice).
- **Scope:** The 60 ranking times of Days 1-60 and the 62 archives that exist in that span (2026-05-07, 2026-05-08, and 2026-05-23 to 2026-07-21; none exist for 2026-05-09 to 2026-05-22).
- **Collected (UTC):** Captures taken daily from 2026-05-07 (the job was stopped on 2026-11-12 when Data API v1 was retired). Facts exported on 2026-12-03.
- **Script:** `tools/export_frl_r1_facts.py`
- **Command:** `python tools/export_frl_r1_facts.py captures --store oos_event_store_60d_v1.sqlite --economics prospective_economics.sqlite --archive oos-capture-archive --out captures`
- **Run logs:** `captures/export.log`
- **Raw files:** captures/EXPORT.json gives the size and SHA-256 of the store, the economics companion, and each of the 62 archives (3.24 GB; not redistributed). The export recomputes frl_r1_capture_check.json from these facts alone and compares it with the reference (captures/EXPORT.json, self_check).
- **Terms:** Derived data of this study, CC BY 4.0 (LICENSE-data); the captured prices are Polymarket public API data.
- **Used for:** Section 2.1; Table E.5, the four snapshot rows.

<a id="v1_v2"></a>

### `v1_v2/`: Data API v1 and v2 facts

v1 and v2 record facts by wallet index: the count and SHA-256 of the sorted BUY trade keys on the v1 dates in each source, and, for every position on a condition that settled in the scoring window, the v1 and v2 scoring fields (average price, bought shares, realized PnL, outcome), payout, and v2 status.

| file | contents |
|---|---|
| `wallets.json` | Per compared wallet (`index` 1-1,052, sorted by address; addresses are not given): `complete` (v1 flag), `v1_buy_keys` and `v2_buy_keys` (BUY trade keys on the v1 dates), `v1_keys_sha256` and `v2_keys_sha256` (SHA-256 of the sorted key list), near-match counts, and `v2_scored_rows_by_status`. |
| `scored_positions.parquet` | One row per (wallet, condition, token) on a condition that settled in the scoring window, in either source, ordered by wallet index: `wallet_index`; for `v1` and `v2`: `_present`, `_avg_price`, `_total_bought` (shares), `_realized_pnl` (USDC), `_outcome`, `_payout` (on-chain payout of that side); and `v2_status` (`CLOSED`, `REDEEMABLE`). |
| `raw_files.json` | Per wallet index: SHA-256 of the v1 history file and of the v2 trade and position files. |

Where the data came from:

- **Source:** v1: the frozen Data API v1 wallet histories of the core backtest (one file per wallet with trades and closed positions; paths in the v1 event store). v2: the re-pull of the same wallets through Polymarket Data API v2 (analysis/studies/d1_rebuild/frl_r1_v2_repull.py, mode taker_positions): /v2/trades and /v2/positions. Conditions and payouts: the frozen condition-resolution map (condition_resolution_map_v2.sqlite).
- **Query:** v2 trades: user=<wallet>, side=BUY, taker_only=true, start=1763942400 (2025-11-24), end=1784678399 (2026-07-21), limit=500, cursor pages; v2 positions: user=<wallet>, every status. Compared: BUY trades on the v1 dates (2026-05-23 to 2026-07-21) by trade key (transaction, token, side, size, price, time); positions by (condition, token) on conditions that settled in the scoring window (2026-02-22 to 2026-07-21).
- **Scope:** The 1,054 wallets of the frozen list; 1,052 complete in v2 (2 contract-style wallets return HTTP 400). Wallets are named by index only.
- **Collected (UTC):** v2 re-pull: 2026-12-02, ended 22:03 (37,805,711 BUY trades and 9,884,383 position records from 103,419 requests). Facts exported on 2026-12-03.
- **Scripts:** `analysis/studies/d1_rebuild/frl_r1_v2_repull.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_v2_repull --mode taker_positions`
  - `python tools/export_frl_r1_facts.py v1v2 --v1-store oos_event_store_60d_v1.sqlite --repull v2_repull --condition-db condition_resolution_map_v2.sqlite --out v1_v2`
- **Run logs:** `v1_v2/export.log`
- **Raw files:** v1_v2/raw_files.json gives the SHA-256 of each wallet's v1 history file, v2 trade file, and v2 position file (by index); v1_v2/EXPORT.json gives the store and the condition map. The raw files (about 14 GB with the all-legs pull) are not redistributed. Trades are compared through the count and SHA-256 of each wallet's sorted key list: the two lists are identical for every wallet, so the counts follow from the digests.
- **Terms:** Derived data of this study, CC BY 4.0 (LICENSE-data); the underlying records are Polymarket public API data.
- **Used for:** Section 2.2; Table E.5, the two Data API rows.

<a id="reruns"></a>

### `reruns/`: Policy reruns

One first-release fact set per rerun (v2 inputs; scores rebuilt from taker buys; scores rebuilt from all fill legs): score rows, buy times, calendar, the candidate trades of the selected unit-days, and the quote lookups recorded by the rerun's price client.

| file | contents |
|---|---|
| `<name>/index.json, scores.jsonl.gz, buys.jsonl.gz, calendar.jsonl.gz, trades.jsonl.gz, supported_slots.jsonl.gz, quotes.jsonl.gz` | The first-release fact layout of Archive 1 above, Section 9, for one rerun (`v2_inputs`, `rebuild_taker`, `rebuild_all_legs`). `index.json` lists the wallets as `[unit, address]` pairs, the window, and the strict-clock normalization fingerprints. `quotes.jsonl.gz`: `[asset, condition_id, target, secondary, status, observation]`, where `secondary` is 1 when the secondary price history was allowed and `observation` holds the observed time `t`, price `p`, and `source`. |
| `<name>/store_build.json` | Record of the store build (wallet sources, counts, overlay); provenance only. |

Where the data came from:

- **Source:** Event stores built by the Part 2 scripts with the core ingestion code: v2_inputs from the v2 re-pull (frl_r1_v1_v2_compare.py store); rebuild_taker and rebuild_all_legs with scores rebuilt from the re-pulled trades (frl_r1_rebuild_ranking.py store --mode taker or --mode all_legs). For each, the simulation context that the core engine built from the store, and the quote lookups that the rerun's price client recorded (CLOB price history and the frozen caches).
- **Query:** The fact layout of the first release (prepare_copy_trading_inputs.Prepare.expansion): score rows of the complete wallets outside the entity exclusions, all buy times, the calendar, the buy trades of the unit-days that the rerun's selection holds, and every recorded quote lookup.
- **Scope:** Days 1-60 (2026-05-23 to 2026-07-21), the baseline Brier case.
- **Collected (UTC):** v2_inputs: store 2026-12-02 22:15-22:52, rerun 22:52-22:57. rebuild_taker: 2026-12-02 22:58-23:11. rebuild_all_legs: all-legs pull ended 2026-12-03 03:50 (134,280,109 BUY fill legs, 273,208 requests); store and rerun 03:51-04:19. Facts exported on 2026-12-03.
- **Scripts:** `analysis/studies/d1_rebuild/frl_r1_v1_v2_compare.py`; `analysis/studies/d1_rebuild/frl_r1_rebuild_ranking.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_v1_v2_compare store ... ; ... rerun ...`
  - `python -m analysis.studies.d1_rebuild.frl_r1_rebuild_ranking store --mode taker|all_legs ... ; ... rerun ...`
  - `python tools/export_frl_r1_facts.py reruns --r1-root R1_ROOT --workspace W --v1-data-root V1 --work SCRATCH --out reruns`
- **Run logs:** `reruns/export.log`
- **Raw files:** reruns/EXPORT.json gives the size and SHA-256 of each store, context, overlay, selection, and lookup table. reruns/<name>/store_build.json is the store build record. The export replays each rerun from these facts alone and compares it with the reference (reruns/EXPORT.json, self_check).
- **Terms:** Derived data of this study, CC BY 4.0 (LICENSE-data); prices are Polymarket public data.
- **Used for:** Sections 2.1 and 2.2; Table E.5, rebuild and v2 rows.

<a id="midrange"></a>

### `midrange/`: Midrange rule

Additions to the first-release facts of each arm for the midrange rule: the average price of each score row (by resolution_id), the unit-days that only the midrange rule selects with their buy trades, and the quote lookups recorded by the midrange run.

| file | contents |
|---|---|
| `<arm>/index.json` | For arm `historical`, `prospective60`, or `prospective150`: the first-release index it adds to (with its SHA-256) and the names of the files below. |
| `<arm>/average_prices.jsonl.gz` | `[resolution_id, average_price]` for every score row of the first-release facts of the arm, in their order; `null` where the economics companion has no price. |
| `<arm>/supported_slots.jsonl.gz, <arm>/trades.jsonl.gz` | The unit-days that only the midrange rule selects (`[day, unit]`) and their buy trades (first-release trade columns). |
| `<arm>/quotes.jsonl.gz` | The quote lookups of the midrange run (first-release quote columns). |

Where the data came from:

- **Source:** The first-release facts of each arm (frl-v1 data ZIP, expansion/<arm>/), the economics companions of the methods-expansion workspace (average price of each score row), the selections and recorded quote lookups of the midrange run (frl_r1_midrange.py), and the frozen simulation contexts of the workspace (the buy trades of the extra unit-days).
- **Query:** For each score row of the first-release facts, its average price by resolution_id. The unit-days that the midrange run's selections hold and the first-release facts do not, with their buy trades. Every quote lookup of the midrange run.
- **Scope:** Arms historical, Days 1-60 (prospective60), and Days 1-150 (prospective150).
- **Collected (UTC):** Midrange run: 2026-12-02 16:20-16:44. Facts exported on 2026-12-03.
- **Rule:** Midrange Brier rule of Table 4: only positions with average price in [0.15, 0.85] are scored and counted; the lookback, minimum history, delay, premium, and follow cap match the baseline.
- **Scripts:** `analysis/studies/d1_rebuild/frl_r1_midrange.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_midrange --root ROOT --workspace W --out midrange`
  - `python tools/export_frl_r1_facts.py midrange --r1-root R1_ROOT --workspace W --v1-data-root V1 --work SCRATCH --out midrange`
- **Run logs:** `midrange/export.log`
- **Raw files:** midrange/EXPORT.json gives the size and SHA-256 of each economics companion, selection, context, and lookup table. The export replays the three arms from these facts and the first-release facts and compares them with the reference (midrange/EXPORT.json, self_check).
- **Used for:** Table 4, midrange row; Section 4.2.

<a id="book_validation"></a>

### `book_validation/`: Rebuild-accuracy hours

PMXT v2 rows of the hours drawn with the seed for the rebuild-accuracy check (each drawn hour and the six hours before it): every row of the sampled assets, and the two snapshot rows (time only) of every other asset with a snapshot pair, so that the seeded sample is drawn from the same set.

| file | contents |
|---|---|
| `hours/<hour>.parquet` | For each drawn hour and the six hours before it: `asset_id`, `timestamp_received`, `event_type`, `bids`, `asks`, `price`, `size`, `side`, in the order of the hour file. `bids` and `asks` are empty except for sampled assets. |
| `raw_hours.json` | URL, size, and SHA-256 of each hour file read (`validation_raw_hours`). |

Where the data came from:

- **Source:** PMXT v2 archive (Pendulum Flow mirror https://dl.pendulumflow.com/pmxt/v2/), the same archive as order_book/.
- **Query:** The six hours drawn with the seed (three from 2026-05-16 to 2026-05-22 and three from 2026-07-22 to 2026-08-08, without degraded days) and the six hours before each. Each hour file was checked against the published SHA-256 list. Kept: every row of the assets that either run samples (book snapshots with their levels, level updates, trade prints), and, for every other asset with a snapshot pair in either run, its two pair snapshots with the times only (levels removed). With these rows, frl_r1_book_validation.validate_hour finds the same pairs and draws the same seeded sample as on the full hour files; the export checks this.
- **Scope:** Hours 2026-05-16T21, 2026-05-17T15, 2026-05-19T06, 2026-07-22T05, 2026-07-24T19, 2026-08-07T13 and the six hours before each.
- **Collected (UTC):** First run 2026-12-02 (full hour files, deleted after use). Extract downloaded again and exported on 2026-12-03.
- **Scripts:** `analysis/studies/d1_rebuild/frl_r1_book_validation.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_book_validation --sums pmxt_v2_SHA256SUMS.txt --out-dir validation [--min-gap-minutes 30 --max-gap-minutes 360 --previous-hours 6]`
  - `python tools/export_frl_r1_facts.py validation --sums pmxt_v2_SHA256SUMS.txt --work SCRATCH --out book_validation`
- **Run logs:** `book_validation/export.log`
- **Raw files:** book_validation/raw_hours.json gives the URL, size, and SHA-256 of each hour file (equal to the published values). The hour files are not redistributed.
- **Terms:** PMXT data, CC BY 4.0, credited to PMXT and mirrored unmodified by Pendulum Flow.
- **Used for:** Appendix E: rebuild accuracy (six hours outside Days 1-60, drawn with a fixed seed).

<a id="receipts"></a>

### `receipts/`: Receipt check

The Polygon JSON-RPC replies (transaction receipts and block headers) that the receipt check of the Table E.3 note read for its 20 seeded buyer legs.

| file | contents |
|---|---|
| `rpc_replies.json` | `replies`: `method`, `params`, and `result` of each JSON-RPC call; `rpc`, `recorded_utc` (`receipt_rpc_replies`). |

Where the data came from:

- **Source:** Polygon PoS JSON-RPC (https://polygon.gateway.tenderly.co): eth_getTransactionReceipt and, where needed, eth_getBlockByNumber.
- **Query:** The 20 buyer legs drawn with the seed 20261202 from the 282 legs that Section 3 uses (trades without a usable R1 book; windows W1-W3; all fill legs), as in frl_r1_other_buyers.run_receipts.
- **Scope:** 20 transactions. Receipts are public chain data and do not change.
- **Collected (UTC):** First run 2026-12-02 16:15. Replies recorded on 2026-12-03 by running the same check again with a recording client; the run must equal the first one.
- **Scripts:** `analysis/studies/d1_rebuild/frl_r1_other_buyers.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - `python -m analysis.studies.d1_rebuild.frl_r1_other_buyers --receipts ...`
  - `python tools/export_frl_r1_facts.py receipts --r1-root R1_ROOT --v1-data-root V1 --work SCRATCH --out receipts`
- **Run logs:** `receipts/export.log`
- **Raw files:** receipts/rpc_replies.json holds the replies themselves.
- **Terms:** Public blockchain data.
- **Used for:** Table E.3 note (the feed's buyer legs agree with their on-chain receipts).

<a id="world_cup"></a>

### `world_cup/`: World Cup cross-check

The per-trade rows of the World Cup order-book audit (2026-12-01; leader pseudonyms only) for the cross-check of the Table E.1 note.

| file | contents |
|---|---|
| `l2_entry_book_audit_20261130_follows.json.gz` | 206 audit rows (`world_cup_rows`): `target`, `rule`, `lag_s`, `leader_wallet` (pseudonym), `conditionId`, `outcome_side`, `trade_ts`, `mid`, `leader_price`, `payout`, `best_ask`, `best_bid`, and the audit's own fill fields. |
| `l2_entry_book_audit_20261130.json` | The audit summary: design, inputs, corpus listing, and funnel. |

Where the data came from:

- **Source:** The World Cup order-book audit of 2026-11-30 (analysis/studies/d1_rebuild/l2_entry_book_audit.py), which matched the Days 1-60 follows to the order-book snapshots that our own collector saved during the 2026 World Cup (525,159 files).
- **Query:** Its per-trade output rows (l2_entry_book_audit_20261130_follows.json.gz) and summary (l2_entry_book_audit_20261130.json), copied unchanged.
- **Scope:** 206 rows (target, rule, and lag variants) for the trades with a snapshot of the token; the cross-check uses the primary variant (t_p, both clocks, 60 s): 26 trades.
- **Collected (UTC):** Audit output written 2026-12-01 01:13.
- **Scripts:** `analysis/studies/d1_rebuild/l2_entry_book_audit.py`; `tools/export_frl_r1_facts.py`
- **Commands:**
  - see l2_entry_book_audit_20261130.json, producer and inputs
  - `python tools/export_frl_r1_facts.py world-cup --audit-dir analysis/metrics_v2/l2_entry_book_20261130 --out world_cup`
- **Run logs:** `world_cup/export.log`
- **Raw files:** The collector's snapshot files are not redistributed; the audit summary records their count and the SHA-256 of their listing.
- **Used for:** Table E.1 note (World Cup order-book collector cross-check).

<a id="logs"></a>

### `logs/`: Collection logs

| file | contents |
|---|---|
| `*.log` | Collection run logs, unchanged (UTC times). |

Where the data came from:

- **Source:** The run logs of the collection runs, copied unchanged.
- **Scope:** One log per collection run; times are UTC (the collection machine runs on UTC).
- **Collected (UTC):** As in each log.
- **Used for:** Provenance only.
