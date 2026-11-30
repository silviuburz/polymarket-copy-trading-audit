# Data Dictionary (`polymarket-copy-trading-data.zip`)

This file documents every file, column, field, and unit of measurement in the
frozen normalized input archive `polymarket-copy-trading-data.zip` in `frl-v1`.
The [README](README.md#full-offline-reproduction-from-frozen-inputs) gives the
release download and archive checksum. Original
derived datasets, schemas, manifests, and documentation are licensed under
[CC-BY-4.0](LICENSE-data); third-party source records are not relicensed and
remain subject to their source terms.

The archive extracts `polymarket-copy-trading-data/`, containing
`input_manifest.json` (SHA-256
`d6adb22c18cd3618c74d39cf8022b75ab0ca33aab97ff2a5204d414f3ee5d569`) and `67`
normalized data files (`1,039,932,690` bytes uncompressed) processed from
public Polymarket Data API, Gamma API, CLOB price-history, and Polygon JSON-RPC
records using the collection and normalization modules in `analysis/clients/`
and `analysis/collectors/`. Formal machine-checked schemas are defined in
[tools/copy_trading_reproduction_contract.json](tools/copy_trading_reproduction_contract.json).

---

## Global Units and Identifier Conventions

| Quantity | Unit / Domain | Notes |
|---|---|---|
| Timestamps (`*_ts`, `ts`, `timestamp`, `start`, `end`) | Integer Unix epoch seconds (UTC) | Strict ordering enforced across scoring, trade, entry, quote, and settlement clocks |
| Calendar days (`day`, `utc_day`) | Integer UTC epoch day (`floor(ts / 86400)`) or ISO-8601 `YYYY-MM-DD` where noted | Used for daily ranking cutoffs and longitudinal windows |
| Share prices (`leader_price`, `follower_mid_price`, `avg_price`, `price`) | USDC per binary outcome share (`[0, 1]` where admissible) | Raw API average-position-price anomalies outside `[0, 1]` are preserved in `scoring/` for sensitivity checks |
| Binary payouts (`outcome`, `binary_payout`, `payout`) | USDC per share at settlement (`{0.0, 1.0}`) | Indexed to the exact traded outcome token |
| Trade size (`size`) | Outcome token shares (floating-point) | Raw trade share quantity |
| Position cost / PnL (`cost`, `pnl`, `stake`) | USDC | Follower simulation uses a fixed `$100.0` notional stake and `$0.01` execution premium |
| Squared error (`brier`, `squared_price_gap`) | Squared probability / price units (`(avg_price - payout)^2`) | Lower values indicate better calibration |
| Derived returns & contrasts | Percent (`%`) for returns; percentage points (`pp`) for differences | Recomputed during `tools/reproduce_copy_trading.py`; never stored in `follow_facts` inputs |
| Wallet identifiers (`leader_wallet`, `wallet`, `unit`) | Pseudonymous wallet key or non-negative integer unit index within arm | Checked-in reference summaries under `analysis/metrics_v2/` replace raw addresses with keyed aliases |
| Market / token identifiers (`conditionId`, `condition_id`, `asset`) | `0x`-prefixed 32-byte condition hash and conditional-token `asset` ID | Polygon CTF (`ConditionalTokens`) identifiers |

---

## Archive File Inventory and Column Schemas (`67` Data Files + Manifest)

### 1. Root Manifest and Lineage Metadata (`7` files + `input_manifest.json`)

- `input_manifest.json`: Master manifest listing `schema_version`, `bundle_format` (`copy-trading-normalized-facts-v1`), `contract_sha256`, `available_components`, and the relative `path`, `bytes`, `sha256`, `role`, and `schema` of all `67` files.
- `source_lineage.json`, `upstream_input_manifest.json`, `upstream_source_lineage.json`, `lineage/input_manifest_*.json`, `lineage/source_lineage_*.json`, `lineage/fragments/*.json` (`7` files total): Cryptographic SHA-256 lineage records linking normalized bundle files to upstream capture artifacts. Source paths retained as provenance metadata are not needed to run the replay.

### 2. Study Declarations (`declarations/` — `3` files)

- `declarations/study_protocol.json` (`role: study_protocol`): Pre-window design and locked wallet-universe records, including the 90-day lookback, minimum of `10` resolved positions, top-`10` daily ranking, `3,600 s` target delay, `$0.01` premium, `$100` stake, and the planned Days 1-60 calendar window.
- `declarations/capture_metadata.json` (`role: capture_metadata`): Leaderboard snapshot capture date (`2026-05-02`), list structure (`40` category-period PnL lists), and unique address count (`1,054`).
- `declarations/entity_exclusions.json` (`role: entity_exclusions`): Non-user Polymarket protocol/exchange contract addresses excluded prior to leaderboard ranking (`2` addresses).

### 3. Baseline Accepted-Event Facts (`primary/` — `4` JSON files, schema `follow_facts`)

Files:
- `primary/historical.json` (`role: follows_historical`, `3,815` rows)
- `primary/prospective.json` (`role: follows_prospective`, Days 1-60, `1,476` rows)
- `primary/random_complete.json` (`role: follows_random_complete`, `2,311` rows)
- `primary/random_all.json` (`role: follows_random_all`, `1,448` rows)

Top-level keys: `schema_version` (int), `window` (`start_ts`, `end_ts` in UTC seconds), `rows` (array of objects). Derived fields (`follower_return_pct`, `follower_pnl`, `follower_fill_price`, `trade_brier`) are forbidden in inputs and recomputed from scratch.

Row columns:
- `trade_ts` (int, UTC seconds): Leader BUY execution timestamp $t$.
- `entry_ts` (int, UTC seconds): Target follower entry timestamp $t + \Delta$.
- `oracle_price_ts` (int, UTC seconds): Timestamp $t_p$ of first exact-token public price observation at or after `entry_ts`.
- `leader_wallet` (string): Leader or random-pool wallet identifier.
- `conditionId` (string): Polymarket condition identifier.
- `outcome_side` (string): Traded binary outcome label (e.g., `"Yes"` / `"No"` or named outcome).
- `leader_price` (float, USDC/share): Leader BUY execution price.
- `follower_mid_price` (float, USDC/share): Observed exact-token public price at `oracle_price_ts`.
- `price_source` (string): Price-store provenance tag (`direct_history` or `clob_fallback`).
- `outcome` (float, `{0.0, 1.0}` USDC/share): Resolved payout of the traded token.
- `resolution_ts` (int, UTC seconds): Common condition settlement timestamp $t_r$.

### 4. Endpoint Accounting (`accounting/` — `1` JSON file)

- `accounting/endpoint_components.json` (`role: accounting_endpoint_facts`): Pre-tabulated wallet and condition coverage counts across API endpoints used to verify Section 3 and Supplement S6 accounting identities.

### 5. Scoring-Input Diagnostics (`scoring/` — `2` gzipped JSON files)

- `scoring/scoring_source_inputs_historical_20261024.json.gz` (`role: scoring_historical`)
- `scoring/scoring_source_inputs_prospective_20261024.json.gz` (`role: scoring_prospective`)

Contain ordered per-wallet resolved-position series (`wallet`, `resolution_ts` in UTC seconds, raw `avg_price` in USDC/share including out-of-bounds negative values, and `binary_payout` in `{0.0, 1.0}`) used to recompute raw, `[0, 1]`-clipped, and out-of-bounds-excluded Brier rankings (Appendix A, Table S8).

### 6. Candidate-Frame and Settlement-Clock Substitution (`candidate/` and `clocks/` — `10` files)

- `candidate/original_candidate_facts.json.gz` (`role: candidate_facts`): All `14,400` Days 1-60 selected-wallet BUY candidates with trade, common condition settlement, wallet-close timestamp, follow-cap key, and cached quote records.
- `clocks/a1_quote_updates.jsonl.gz` (`role: clock_backfill_quotes`, schema `clock_backfill_quotes_v1`): Complete pre-settlement quote observations (`sequence`, `store_event_id`, `event_key_sha256`, `quote`) for candidates not in the initial execution cache (Section 3, Table 2).
- `clocks/a2_index.json` (`role: wallet_clock_inputs`, schema `wallet_clock_inputs_v1`) and `7` child files:
  - `clocks/a2_units.json` (`unit`, `wallet_tie_key`)
  - `clocks/a2_common_scores.jsonl.gz` & `clocks/a2_wallet_scores.jsonl.gz` (`[timestamp, unit, squared_price_gap]`)
  - `clocks/a2_calendar.jsonl.gz` (`[utc_day, ranking_ts]`)
  - `clocks/a2_supported_slots.jsonl.gz` (`[utc_day, unit]`)
  - `clocks/a2_trade_union.jsonl.gz` (`[event_id, trade_ts, ranking_ts, unit, asset, conditionId, outcome_side, store_status, common_res_ts, wallet_close_ts, outcome]`)
  - `clocks/a2_policy_quote_calls.jsonl.gz` (`policy`, `ordinal`, `event_id`, `asset`, `conditionId`, `target`, `quote` with status `available | no_observation | unavailable`)

### 7. Split-Half Persistence Inputs (`persistence/` — `2` gzipped JSONL files, schema `mapped_positions`)

- `persistence/leaderboard.jsonl.gz` (`role: persistence_leaderboard`)
- `persistence/random.jsonl.gz` (`role: persistence_random`)

Each line is `{"wallet": <id>, "positions": [[resolution_ts, avg_price, binary_payout], ...]}` (or `null` for unmapped positions), with `resolution_ts` in UTC seconds, `avg_price` in USDC/share, and `binary_payout` in `{0.0, 1.0}` USDC/share (Section 4.1, Table S2, Figures 3 and S1).

### 8. Daily Leaderboard Churn (`churn/` — `1` gzipped JSON file)

- `churn/daily_ranks.json.gz` (`role: daily_rank_facts`): Normalized daily rank vectors and prefix-quality flags across the `166`-day prospective ranking series used to compute lag-1/7/14/30 top-10 Jaccard overlaps and leader spell lengths (Section 4.2, Table S9).

### 9. Two-Stage Sensitivity and 150-Day Longitudinal Grids (`expansion/` — `22` files, schema `expansion`)

Three arm directories — `expansion/historical/`, `expansion/prospective60/` (Days 1-60), and `expansion/prospective150/` (Days 1-150) — each containing `index.json` plus six gzipped JSONL tables, alongside `expansion/recorded_quote_failures.jsonl.gz` (`role: frozen_quote_failures`):

- `scores.jsonl.gz` columns: `[resolution_id, unit, ts, brier, won, legacy_roi, pnl, cost]` (`ts` in UTC seconds; `brier` in squared price units; `won` in `{0, 1}`; `legacy_roi` ratio; `pnl` and `cost` in USDC).
- `trades.jsonl.gz` columns: `[event_id, unit, ts, day, asset, condition_id, label, side, leader_price, size, resolution_status, resolution_ts, payout, clock_source]` (`ts`, `resolution_ts` in UTC seconds; `day` in UTC epoch days; `leader_price` and `payout` in USDC/share; `size` in shares).
- `quotes.jsonl.gz` columns: `[asset, condition_id, target, secondary, status, observation]` (`target` and `secondary` timestamps in UTC seconds; `status` in `{"available", "empty"}`; `observation` carries observed timestamp and USDC/share price).
- `buys.jsonl.gz` columns: `[unit, timestamps]` (ordered array of BUY timestamps in UTC seconds for recent-activity filters).
- `supported_slots.jsonl.gz` columns: `[day, unit]` (UTC epoch day and unit index).
- `calendar.jsonl.gz` columns: `[day, first_processed_trade_ts]` (UTC epoch day and daily ranking cutoff timestamp in UTC seconds).

### 10. Source, Chain-RPC, Candidate-Accounting, and Delay Audits (`source_audits/` — `15` files)

- `source_audits/condition_fields.jsonl.gz` (`role: audit_conditions`, `993,381` rows): `[condition_id, resolution_ts, outcomes, outcomes_by_index, stored_exclusion_reason, clock_source]` (Section 3, Supplement S6).
- `source_audits/raw_reference_panel.json.gz` (`role: audit_reference_panel`, `100` events) & `source_audits/raw_reference_full_panel.json.gz` (`role: audit_reference_full_panel`, `1,470` direct-history Days 1-60 events): Joined `panel_event`, `ledger`, `raw_trades`, `closed_positions`, `reference`, and `quote` records (Section 3, Appendix A).
- `source_audits/chain_sample.json` (`role: audit_chain_sample`, `15` trade events), `source_audits/chain_rpc.jsonl.gz` (`role: audit_chain_rpc`), `source_audits/candidate_chain_sample.json` (`role: audit_candidate_chain_sample`, `30` conditions), and `source_audits/candidate_chain_rpc.jsonl.gz` (`role: audit_candidate_chain_rpc`): Deterministic on-chain sample specifications and immutable cached Polygon JSON-RPC (`eth_getTransactionReceipt`, `eth_getBlockByNumber`, `eth_getLogs`) responses (Section 3, Appendix A).
- `source_audits/historical_candidate_index.json` (`role: audit_candidate_historical`), `historical_trades.jsonl.gz`, `historical_scores.jsonl.gz`, `prospective_candidate_index.json` (`role: audit_candidate_prospective`), `prospective_trades.jsonl.gz`, and `prospective_scores.jsonl.gz`: Full included-wallet trade and score tapes used to reconcile first-exit candidate accounting (`22,204` historical and `14,400` Days 1-60 selected BUY candidates; Appendix A, Supplement S5).
- `source_audits/delay_accepted_observations.json.gz` (`role: audit_delay_observations`) and `source_audits/delay_one_minute_remaining_lookups.json.gz` (`role: audit_delay_one_minute_lookups`): Exact-token quote observations across target delays (`1, 5, 15, 30, 60` minutes; Section 4.1, Appendix C).
