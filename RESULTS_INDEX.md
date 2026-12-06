# Results Index

This file shows where each number in the article and its online supplement
comes from: the output file in this repository and the field inside it. To
check a number, open the file and look up the field; nothing needs to run.
The [README](README.md) explains how to recompute the outputs from the frozen
data, and the [data dictionary](DATA_DICTIONARY.md) describes the inputs.

- [Part 1: Core Backtest, Sensitivity Grid, and Figures](#part-1-core-backtest-sensitivity-grid-and-figures):
  the output files behind each table and figure (Tables 1-5, A.1-A.3, B.1,
  C.1, and S1-S13; Figures 1-4, S1, and S2).
- [Part 2: Order-Book, Oracle-Timing, Midrange, and API Checks](#part-2-order-book-oracle-timing-midrange-and-api-checks):
  the field of each number of Appendix E, the midrange row of Table 4, and
  the related text.

The reference outputs are in [`analysis/metrics_v2/`](analysis/metrics_v2/).
A run writes the same files to `reproduced/analysis/metrics_v2/` (Part 1) or
`reproduced_r1/analysis/metrics_v2/` (Part 2).

**How to read a field.** A field such as
`/arms/prospective_days_1_60/baseline/mean_pct` is a path inside a JSON file:
open the file, then key `arms`, then `prospective_days_1_60`, then `baseline`,
then `mean_pct`. In the return blocks of Part 1, `baseline` holds the returns
under the archived-price rule (the archived price m plus the premium
c = $0.01), and `floors.leader_fill_floor` holds the returns under the
leader-price floor, max(m + c, p_leader). Part 2 calls the same two rules
`stub` and `floor`.

## The headline result

On the same 1,470 copied trades of Days 1-60, in the block
`arms.prospective_days_1_60` of
[`leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json):

- archived-price rule: `baseline.mean_pct` is +20.53%;
- leader-price floor: `floors.leader_fill_floor.summary.mean_pct` is -0.58%;
- the leaders' own return on the same trades, held to settlement at their own
  fill: `leader_own_return_same_events.mean_pct` is +6.89%. The archived-price
  rule gives the delayed copier about three times this return.

These numbers compare price rules on the same trades; they do not test
executable quotes. The sensitivity grid is in
[`leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json).
Its `overview` block gives, for the historical, 60-, 120-, and 150-day windows,
the number of cases with a positive mean (`mean_above_zero`) and with a 95%
interval wholly above zero (`ci95_above_zero`). The 1,030 cases do not count
views of existing cases.

## Part 1: Core Backtest, Sensitivity Grid, and Figures

The Part 1 run, `tools/reproduce_copy_trading.py`, recomputes every file in the
tables of this part. Its modules are `copy_trading_repro_numeric.py` (returns,
intervals, comparison pools, persistence, the bootstrap, ranking-input
sensitivity, and the synthetic grid), `copy_trading_repro_expansion.py` (the
1,030-case grid and the 150-day checkpoints), `copy_trading_repro_audits.py`
(the validator cases, condition exclusions, and the source, chain, follow-cap,
and delay audits), and `copy_trading_repro_clocks.py` (the clock audits). All
paths are in `analysis/metrics_v2/`.

### Article tables

| table | files |
|---|---|
| Table 1: four-clock requirements | none (the definitions of Section 2.1) |
| Table 2: settlement-clock substitution after ranking | [`rsos_investigations_20261025/investigation_a1_backfilled_candidate_clock.json`](analysis/metrics_v2/rsos_investigations_20261025/investigation_a1_backfilled_candidate_clock.json) (paired candidate audit), [`leader_price_floor_a1_clock_20261119.json`](analysis/metrics_v2/leader_price_floor_a1_clock_20261119.json) (returns under both price rules) |
| Table 3: event and leader returns | [`leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json), [`oos_condition_map_sqlite_60d/concentration_temporal_audit.json`](analysis/metrics_v2/oos_condition_map_sqlite_60d/concentration_temporal_audit.json), [`leader_inference_audit_60d.json`](analysis/metrics_v2/leader_inference_audit_60d.json) |
| Table 4: leader-identification grid | [`leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json), [`methods_expansion_20261112/d2_leader_identification_funnel.json`](analysis/metrics_v2/methods_expansion_20261112/d2_leader_identification_funnel.json); midrange row: [Part 2](#table-4-midrange-row) |
| Table 5: follow caps, price gates, and delays | [`leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json), [`methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json`](analysis/metrics_v2/methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json), [`methods_expansion_20261112/d4_execution_stage_grid.json`](analysis/metrics_v2/methods_expansion_20261112/d4_execution_stage_grid.json) |
| Table A.1: frozen baseline samples | [`historical_condition_map_sqlite/complete_wallets_summary.json`](analysis/metrics_v2/historical_condition_map_sqlite/complete_wallets_summary.json), [`oos_condition_map_sqlite_60d/complete_wallets_summary.json`](analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_summary.json), [`policy_freeze_20260522.json`](analysis/metrics_v2/policy_freeze_20260522.json) |
| Table A.2: 24-case validator | [`schema_baseline_20261024.json`](analysis/metrics_v2/schema_baseline_20261024.json) (case verdicts), [`protocol_validation_20261024.json`](analysis/metrics_v2/protocol_validation_20261024.json) (totals) |
| Table A.3: candidate first-exit accounting | [`protocol_validation_20261024.json`](analysis/metrics_v2/protocol_validation_20261024.json) |
| Table B.1: Days 1-60 holding-time partition | [`leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) |
| Table C.1: reaction-delay sensitivity on fixed events | [`leader_price_floor_delay_60d_20261119.json`](analysis/metrics_v2/leader_price_floor_delay_60d_20261119.json) (floor), [`wi212_latency_decay_audit_60d.json`](analysis/metrics_v2/wi212_latency_decay_audit_60d.json) (archived price) |
| Tables E.1-E.5: order-book, oracle-timing, and API checks | [Part 2](#part-2-order-book-oracle-timing-midrange-and-api-checks) |

Table 2 compares two follow-cap paths among the candidates that both clocks
classify; it gives no policy returns. The returns of the full policies under
the wallet clock are in
[`leader_price_floor_a2_wallet_clock_20261119.json`](analysis/metrics_v2/leader_price_floor_a2_wallet_clock_20261119.json)
(Section 3).

### Online supplement tables

| table | files |
|---|---|
| Table S1: random-pool matched and standardized contrasts | `leader_price_floor_primary_20261119.json`, `condition_map_matched_pool_contrast_complete_random.json`, `condition_map_matched_pool_contrast_all_random.json`, `random_condition_map_sqlite/complete_wallets_summary.json`, `random_condition_map_sqlite/all_wallets_sensitivity_summary.json` |
| Table S2: split-half Brier rank persistence | `persistence_reanalysis_20261114/wi210_persistence_style_audit.json`, `persistence_reanalysis_20261114/wi210_persistence_style_audit_min10.json`, `persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-04-01_min10.json`, `persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-10-01_min10.json` |
| Table S3: synthetic prevalence-by-edge grid | `wi207_breakeven_prevalence_grid.json`, `wi207_breakeven_prevalence_grid_audit.json` |
| Table S4: price-support bands and holding horizons | `leader_price_floor_primary_20261119.json`, `leader_price_floor_cases_20261119.json`, `historical_condition_map_sqlite/complete_wallets_summary.json`, `oos_condition_map_sqlite_60d/complete_wallets_summary.json` |
| Table S5: bootstrap inclusion of the dominant leaders | `leader_price_floor_primary_20261119.json`, `reviewer_revision_audit_20260726.json` |
| Table S6: the 18 invalid contract test cases | `protocol_validation_20261024.json`, `schema_baseline_20261024.json` |
| Table S7: intervals clustered by condition and by entry week | `leader_price_floor_primary_20261119.json`, `protocol_validation_20261024.json` |
| Table S8: negative average-position prices | `scoring_source_semantics_20261024.json` |
| Table S9: expanded Stage 1 ranking grid | `leader_price_floor_cases_20261119.json`, `methods_expansion_20261112/d2_leader_identification_funnel.json`, `methods_expansion_20261112/QUOTE_COVERAGE_DIAGNOSTICS.json`, `methods_expansion_20261112/d5_daily_leaderboard_churn_166d.json` |
| Table S10: follow-order decay within spells, and follow horizons | `leader_price_floor_cases_20261119.json`, `methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json` |
| Table S11: end-to-end delays and price gates | `leader_price_floor_cases_20261119.json`, `methods_expansion_20261112/d4_execution_stage_grid.json` |
| Table S12: calendar windows and 30-day blocks | `leader_price_floor_cases_20261119.json`, `methods_expansion_20261112/d1_extended_oos_120d_150d_summary.json` |
| Table S13: cumulative 30-, 60-, 90-, 120-, and 150-day checkpoints | `leader_price_floor_cases_20261119.json`, `methods_expansion_20261114/d1_cumulative_checkpoints.json` |

### Figures

The figures are in `docs/research/paper_copy_trading/submission/figures/`, each
as `.pdf`, `.png`, and `.sources.json` (the scripts and input files that made
it). `scripts/make_corrected_figures.py` draws the five figures below from the
listed files. `scripts/make_frl_figures.py` draws the article's Figures 1-4
(`frl/Figure_1` to `frl/Figure_4`). Its Figures 1, 3, and 4 use the same inputs
as the corresponding figures below; only the layout, type size, titles, and
legends differ. Its Figure 2 has no counterpart below: it plots the order-book
values of Tables E.1 and E.2 from the Part 2 summary.

| figure | file | input files |
|---|---|---|
| Figure 1 | `fig_policy_timeline` | none (a diagram of the protocol) |
| Figure 2 | `frl/Figure_2` only | [`frl_r1_book_check_20261202/frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) (Part 2; rule R1 at the price time) |
| Figure 3 | `fig_methods_demonstration` | `leader_price_floor_primary_20261119.json`, `reviewer_revision_audit_20260726.json`, `historical_condition_map_sqlite/complete_wallets_ledger.json.gz`, `oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz`, `wi213_leaderboard_transfer_audit_60d.json` |
| Figure 4 | `fig_protocol_diagnostics` | `leader_price_floor_primary_20261119.json`, `condition_map_matched_pool_contrast_complete_random.json`, `condition_map_matched_pool_contrast_all_random.json`, `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` |
| Figure S1 | `fig_corrected_persistence` | `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` |
| Figure S2 | `fig_corrected_breakeven_grid` | `wi207_breakeven_prevalence_grid.json`, `wi207_breakeven_prevalence_grid_audit.json` |

The record of the clean-room run of December 6, 2026
(`docs/research/paper_copy_trading/release/REPRODUCTION_STATUS.json`) predates
Figure 2 and numbers the article's other figures 1-3; they are now Figures 1,
3, and 4, with the same plots.

### Numbers in the text

These files hold the numbers of sections that have no numbered table of their
own.

| text | files |
|---|---|
| Section 3, Appendix A, and Supplement S6: condition exclusions, Gamma clock fallbacks, and snapshot accounting | `condition_resolution_map_v2_summary.json`, `condition_legacy_exclusion_audit.json`, `wi213_leaderboard_transfer_audit_60d.json` |
| Section 3 and Appendix A: the 1,470-event source audit, 15 trade receipts, 30 settlement checks, and wallet-clock re-ranking | `protocol_full_panel_20261024.json`, `chain_reference_20261024.json`, `candidate_clock_20261025/candidate_clock_chain_20261025.json`, `rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json`, `leader_price_floor_a2_wallet_clock_20261119.json` |
| Appendix A and Supplement S5 and S8: follow-cap suppression, first-exit ledger reconciliation, and ranking-input sensitivity | `follow_cap_binding_audit_20260726.json`, `protocol_validation_20261024.json`, `scoring_source_semantics_20261024.json` |
| Appendix B and Supplement S4: holding horizons, price support, other premiums, and the two dominant leaders | `leader_price_floor_primary_20261119.json`, `leader_price_floor_cases_20261119.json`, `historical_oos_leader_audit_60d.json` |
| Appendix C and Supplement S1 and S2: fixed-event delays, the comparison pool, and persistence | `leader_price_floor_delay_60d_20261119.json`, `wi212_latency_decay_audit_60d.json`, `leader_price_floor_primary_20261119.json`, `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` |
| Appendix D and Supplement S12 and S13: 30-day blocks and cumulative windows | `methods_expansion_20261112/d1_extended_oos_120d_150d_summary.json`, `methods_expansion_20261114/d1_cumulative_checkpoints.json`, `leader_price_floor_cases_20261119.json` |

### Other files

These files are checks and diagnostics, not sources of table cells.

- Recomputed by the Part 1 run:
  `candidate_clock_20261025/candidate_clock_reference_sample_20261025.json`
  (cached on-chain receipt and `ConditionResolution` checks for Appendix A)
  and `candidate_clock_20261025/independent_candidate_check_20261025.json`
  (an independent recalculation of the candidate-clock audit).
- Kept as records, not recomputed: `public_chain_recheck_fresh_20261024.json`
  (a recheck of the 15 trade receipts of Appendix A from public chain data
  alone);
  `methods_expansion_20261112/ENTITY_EXCLUSIONS.json` (the two protocol
  contracts excluded from the ranking), `MIGRATION_DATA_QUALITY.json` (a
  v1-to-v2 data-quality audit), and `VERIFICATION_SUMMARY.json` (the
  verification of the sensitivity grid), all three in
  `methods_expansion_20261112/`; the top-level
  `wi210_persistence_style_audit*.json` files (an earlier persistence
  snapshot: Section 4.1, Table S2, Figure 3, and Figure S1 use the rerun in
  `persistence_reanalysis_20261114/`); `wi208_rtl_component_isolation.json`
  (timing isolation); and
  `oos_condition_map_sqlite_60d/coverage_sensitivity_comparison.json` (60-day
  coverage sensitivity).

---

## Part 2: Order-Book, Oracle-Timing, Midrange, and API Checks

One row for each number of Appendix E, the midrange row of Table 4, and the related text of Sections 2-6:
the number as printed, what it measures, and the field (or the formula over stored fields) that holds it
in the file named in the table header (in a file column where a section draws on many files). The files
are the reference outputs in [`analysis/metrics_v2/frl_r1_book_check_20261202/`](analysis/metrics_v2/frl_r1_book_check_20261202/); a longer path names a Part 1 output. After
the sections of the article come supplementary diagnostics, related Part 1 quantities, and the exact
values behind statements in words such as "most" or "nearly all".

`python tools/frl_r1_results_index.py --check` recomputes all 324 rows from these files in a few
seconds. Shares are percentages, returns are mean percentages, `pp` is a difference in percentage points,
and intervals are 95% confidence intervals clustered by leader. A proposal is an outcome proposal of the
UMA optimistic oracle on Polygon. In field names, `stub` is the archived-price rule and `floor` the
leader-price floor; `R1@t_p` is book rule R1 at the price time t_p (`t_plus_delta`: at the target entry
time t + Delta); `G1` is the two most active wallets, and `G2` is the other 13 leaders.

### Which runner step recomputes each output

Each step of `tools/reproduce_frl_r1.py` reads the folders of Archive 2 named below (see the
[data dictionary](DATA_DICTIONARY.md#archive-2-order-book-oracle-timing-midrange-and-api-checks)).

| runner step | recomputes | from |
|---|---|---|
| `ledger_numbers` | [`frl_r1_ledger_numbers.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_ledger_numbers.json) | [`inputs/`](DATA_DICTIONARY.md#inputs) |
| `book_records` | [`frl_r1_book_check_records.json.gz`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_records.json.gz), [`frl_r1_book_check_records_6h.json.gz`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_records_6h.json.gz) | [`inputs/`](DATA_DICTIONARY.md#inputs), [`order_book/`](DATA_DICTIONARY.md#order_book) |
| `book_summary` | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json), [`frl_r1_book_check_summary_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary_6h.json), [`frl_r1_book_check_consistency_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_consistency_6h.json) | outputs of `book_records` |
| `midpoint` | [`frl_r1_midpoint_probe.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midpoint_probe.json) | [`inputs/`](DATA_DICTIONARY.md#inputs), [`order_book/`](DATA_DICTIONARY.md#order_book), outputs of `book_records` |
| `other_buyers` | [`frl_r1_other_buyers_records.json.gz`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_other_buyers_records.json.gz), [`frl_r1_other_buyers_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_other_buyers_summary.json) | [`inputs/`](DATA_DICTIONARY.md#inputs), [`market_trades/`](DATA_DICTIONARY.md#market_trades), Archive 1, outputs of `book_records` |
| `entry_timing` | [`frl_r1_entry_timing_records.json.gz`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_records.json.gz), [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json), [`frl_r1_open_status_r6.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_open_status_r6.json) | [`inputs/`](DATA_DICTIONARY.md#inputs), [`market_trades/`](DATA_DICTIONARY.md#market_trades), [`oracle/`](DATA_DICTIONARY.md#oracle), outputs of `book_records` |
| `captures` | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | [`captures/`](DATA_DICTIONARY.md#captures) |
| `v1v2` | [`frl_r1_v1_v2_keys.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_keys.json), [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | [`v1_v2/`](DATA_DICTIONARY.md#v1_v2) |
| `reruns` | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json), [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json), [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json), [`frl_r1_rerun_leaders.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rerun_leaders.json), [`frl_r1_rerun_leaders_all_legs.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rerun_leaders_all_legs.json) | [`reruns/`](DATA_DICTIONARY.md#reruns), Archive 1 |
| `midrange` | [`frl_r1_midrange_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midrange_summary.json) | [`midrange/`](DATA_DICTIONARY.md#midrange), Archive 1 |
| `validation` | [`rebuild_validation.json`](analysis/metrics_v2/frl_r1_book_check_20261202/rebuild_validation.json), [`rebuild_validation_trade_prints.json`](analysis/metrics_v2/frl_r1_book_check_20261202/rebuild_validation_trade_prints.json), [`rebuild_validation_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/rebuild_validation_6h.json) | [`order_book/`](DATA_DICTIONARY.md#order_book), [`book_validation/`](DATA_DICTIONARY.md#book_validation) |
| `receipts` | [`frl_r1_receipt_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_receipt_check.json) | [`inputs/`](DATA_DICTIONARY.md#inputs), [`market_trades/`](DATA_DICTIONARY.md#market_trades), [`receipts/`](DATA_DICTIONARY.md#receipts), Archive 1, outputs of `book_records` |
| `world_cup` | [`frl_r1_world_cup_cross_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_world_cup_cross_check.json) | [`world_cup/`](DATA_DICTIONARY.md#world_cup), outputs of `book_records` |

The `world_cup` step also reads the summary of the World Cup order-book audit,
[`analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json`](analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json); Archive 2 holds the same
file in `world_cup/`.

### Section 2.1, Table 1 note

| value | quantity | field in [`frl_r1_ledger_numbers.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_ledger_numbers.json) |
|---|---|---|
| 84.5 | time from the leader's purchase to t_p, median (minutes) | `/elapsed_leader_buy_to_t_p_minutes/median` |
| 70.7 | time from the leader's purchase to t_p, 25th percentile (minutes) | `/elapsed_leader_buy_to_t_p_minutes/p25` |
| 100.9 | time from the leader's purchase to t_p, 75th percentile (minutes) | `/elapsed_leader_buy_to_t_p_minutes/p75` |
| 120 | time from the leader's purchase to t_p, maximum (minutes) | `/elapsed_leader_buy_to_t_p_minutes/max` |

### Section 2.1

| value | quantity | field in [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) |
|---|---|---|
| 2.4% | share of baseline top-ten scored positions in a daily snapshot taken before T_d | `/published_top_ten/totals/share_seen_before` |

### Section 3

| value | quantity | field in [`frl_r1_ledger_numbers.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_ledger_numbers.json) |
|---|---|---|
| 92.4% | trades with m < p_leader | `/pct_mid_below_leader` |
| 86.4% | trades where the floor raises the entry price, m + c < p_leader | `/pct_mid_plus_premium_below_leader` |

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 971 | trades with no book at most 30 minutes old (R1: not captured or stale) | sum of `/R1@t_p/status/all/{missing_hour,not_captured,identity_conflict,stale}` |
| 499 | trades with a book at most 30 minutes old (R1: no ask, thin, or usable) | sum of `/R1@t_p/status/all/{empty_ask_side,thin,usable}` |
| 354 | of those, books with no ask | `/R1@t_p/status/all/empty_ask_side` |
| 132 | usable books (at least $100 offered) | `/R1@t_p/usable_all/n` |
| +7.09% | usable books: archived-price mean return | `/R1@t_p/usable_all/returns_stub/mean_pct` |
| -6.62% | usable books: floor mean return | `/R1@t_p/usable_all/returns_floor/mean_pct` |
| -7.18% | usable books: mean return at the $100 book price | `/R1@t_p/usable_all/returns_book/mean_pct` |

| value | quantity | field in [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json) |
|---|---|---|
| 1,314 | trades with an outcome proposal before t_p | `/public_status/all/all/proposal_before_entry` |
| 148 | open trades with no proposal before entry | `/a_open_and_no_proposal_before_entry/n` |
| +11.12% | those trades: archived-price mean return | `/a_open_and_no_proposal_before_entry/all/returns_stub/mean_pct` |
| -1.28% | those trades: floor mean return | `/a_open_and_no_proposal_before_entry/all/returns_floor/mean_pct` |

### Section 5

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 63 of the 1,329 | usable books of the two most active wallets, of their trades | `/R1@t_p/usable_G1/n` of the sum of `/R1@t_p/status/G1/*` |

### Section 6

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 132 of 1,470 | usable books, of all Days 1-60 copied trades | `/R1@t_p/usable_all/n` of `/n` of `frl_r1_entry_timing_summary.json` |

### Table 4, midrange row

| value | quantity | field in [`frl_r1_midrange_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midrange_summary.json) |
|---|---|---|
| 223 | historical: distinct selected wallets | `/arms/historical/midrange_brier/selected_wallets` |
| 66.8% | historical: share of selected wallets with an accepted follow | `/arms/historical/midrange_brier/active_pct` |
| 7,492 | historical: direct follows | `/arms/historical/midrange_brier/n` |
| -11.23% | historical: floor mean | `/arms/historical/midrange_brier/floor_mean_pct` |
| -8.80% | historical: archived-price mean | `/arms/historical/midrange_brier/stub_mean_pct` |
| 66 | Days 1-150: distinct selected wallets | `/arms/prospective150/midrange_brier/selected_wallets` |
| 54.5% | Days 1-150: share with an accepted follow | `/arms/prospective150/midrange_brier/active_pct` |
| 2,902 | Days 1-150: direct follows | `/arms/prospective150/midrange_brier/n` |
| 2.53 | Days 1-150: effective number of leaders (G_HHI) | `/arms/prospective150/midrange_brier/effective_hhi` |
| -3.62% | Days 1-150: floor mean | `/arms/prospective150/midrange_brier/floor_mean_pct` |
| [-6.19, -1.05] | Days 1-150: floor 95% CI | `/arms/prospective150/midrange_brier/floor_ci95` |
| +0.80% | Days 1-150: archived-price mean | `/arms/prospective150/midrange_brier/stub_mean_pct` |
| -22.19% | Days 1-150: floored equal-leader mean | `/arms/prospective150/midrange_brier/floor_equal_leader_pct` |

### Table 4 note

| value | quantity | field in [`frl_r1_midrange_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midrange_summary.json) |
|---|---|---|
| 631 | median wallets that qualify each day, Days 1-150 | `/arms/prospective150/midrange_brier/daily_qualifying_wallets/median` |
| 426 | minimum wallets that qualify on a day | `/arms/prospective150/midrange_brier/daily_qualifying_wallets/minimum` |
| 722.5 | midrange rule, Days 1-60: median wallets that qualify each day | `/arms/prospective60/midrange_brier/daily_qualifying_wallets/median` |
| 693 | midrange rule, Days 1-60: minimum wallets that qualify on a day | `/arms/prospective60/midrange_brier/daily_qualifying_wallets/minimum` |
| 82 | midrange rule, historical: median wallets that qualify each day | `/arms/historical/midrange_brier/daily_qualifying_wallets/median` |
| 8 | midrange rule, historical: minimum wallets that qualify on a day | `/arms/historical/midrange_brier/daily_qualifying_wallets/minimum` |
| 31 | midrange rule, Days 1-60: distinct selected wallets | `/arms/prospective60/midrange_brier/selected_wallets` |
| 15 | midrange rule, Days 1-60: followed leaders | `/arms/prospective60/midrange_brier/leaders` |
| 1.46 | midrange rule, Days 1-60: effective number of leaders (G_HHI) | `/arms/prospective60/midrange_brier/effective_hhi` |
| -1.35% | midrange rule, Days 1-60: archived-price mean (also Section 4.2) | `/arms/prospective60/midrange_brier/stub_mean_pct` |
| -2.33% | midrange rule, Days 1-60: floor mean | `/arms/prospective60/midrange_brier/floor_mean_pct` |

### Appendix E text

| value | quantity | field in [`rebuild_validation.json`](analysis/metrics_v2/frl_r1_book_check_20261202/rebuild_validation.json) |
|---|---|---|
| 84.8% | R1 rebuild: best ask equal to the later snapshot | `/summary/stated_sell_is_ask/all/best_ask_equal/share` |
| 86.4% | R1 rebuild: $100 average ask price within 0.5 cent | `/summary/stated_sell_is_ask/all/vwap_within_half_cent/share` |
| 96.1% | R1 rebuild: same decision whether $100 can be filled | `/summary/stated_sell_is_ask/all/fill_outcome_equal/share` |

| value | quantity | field in [`rebuild_validation_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/rebuild_validation_6h.json) |
|---|---|---|
| 87.1% | gaps of 30 minutes to six hours: $100 price within 0.5 cent | `/summary/stated_sell_is_ask/all/vwap_within_half_cent/share` |

| value | quantity | field in [`calibration_probe_2026-05-15T12.json`](analysis/metrics_v2/frl_r1_book_check_20261202/calibration_probe_2026-05-15T12.json) |
|---|---|---|
| 28 | calibration hour before the window: 99th percentile of the gaps between snapshots of a token, rounded up (minutes; a stored reading, see 'Not package outputs') | `/book_gap_seconds_q10_q25_q50_q75_q90_q99/5` / 60, rounded up |

| value | quantity | field in [`frl_r1_midpoint_probe.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midpoint_probe.json) |
|---|---|---|
| 137 | observed books with bids and asks | `/summary/all/cases/two_sided` |
| 122 | of which m is within 0.5 cent of the midpoint | `/summary/all/two_sided_m_matches_mid` |
| 353 | books with bids and no ask | `/summary/all/cases/no_ask` |
| 331 | of which m is within 0.5 cent of (best bid + 1) / 2 | `/summary/all/no_ask_m_matches_bid_to_one_mid` |

### Table E.1

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 368 | not captured by the archive; all trades | `/R1@t_p/status/all/not_captured` |
| 349 | not captured by the archive; two most active wallets | `/R1@t_p/status/G1/not_captured` |
| 19 | not captured by the archive; other 13 leaders | `/R1@t_p/status/G2/not_captured` |
| 603 | no snapshot within 30 minutes; all trades | `/R1@t_p/status/all/stale` |
| 554 | no snapshot within 30 minutes; two most active wallets | `/R1@t_p/status/G1/stale` |
| 49 | no snapshot within 30 minutes; other 13 leaders | `/R1@t_p/status/G2/stale` |
| 354 | no ask at any price; all trades | `/R1@t_p/status/all/empty_ask_side` |
| 351 | no ask at any price; two most active wallets | `/R1@t_p/status/G1/empty_ask_side` |
| 3 | no ask at any price; other 13 leaders | `/R1@t_p/status/G2/empty_ask_side` |
| 13 | less than $100 offered; all trades | `/R1@t_p/status/all/thin` |
| 12 | less than $100 offered; two most active wallets | `/R1@t_p/status/G1/thin` |
| 1 | less than $100 offered; other 13 leaders | `/R1@t_p/status/G2/thin` |
| 132 | usable ($100 or more offered); all trades | `/R1@t_p/status/all/usable` |
| 63 | usable ($100 or more offered); two most active wallets | `/R1@t_p/status/G1/usable` |
| 69 | usable ($100 or more offered); other 13 leaders | `/R1@t_p/status/G2/usable` |

### Table E.1 note

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 357 | not captured, on the archive's outage days | `/R1@t_p/status_by_period/degraded/not_captured` |
| 338 | no ask, on other days | `/R1@t_p/status_by_period/other/empty_ask_side` |

| value | quantity | field in [`frl_r1_book_check_summary_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary_6h.json) |
|---|---|---|
| 1,100 | R6: trades with an observed book | sum of `/R6@t_p/status/all/{empty_ask_side,thin,usable}` |
| 837 | R6: observed books with no ask | `/R6@t_p/status/all/empty_ask_side` |
| 368 | R6: not captured | `/R6@t_p/status/all/not_captured` |
| 2 | R6: stale | `/R6@t_p/status/all/stale` |

| value | quantity | field in [`analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json`](analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json) |
|---|---|---|
| 26 | World Cup collector: Days 1-60 trades that it covers | `/variants/observation_t_p\|both_clocks\|60s/aligned_follows` |
| 18 | World Cup collector: of those, trades with no ask at t_p | `/variants/observation_t_p\|both_clocks\|60s/aligned_follows` minus `/variants/observation_t_p\|both_clocks\|60s/with_any_ask` |

| value | quantity | field in [`frl_r1_world_cup_cross_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_world_cup_cross_check.json) |
|---|---|---|
| 4 | World Cup collector and the archive: trades that both observe | `/R1@t_p/counts/both_observed` |

### Table E.2

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 132 (15) | R1, all: usable trades (leaders) | `/R1@t_p/usable_all/n` (`/R1@t_p/usable_all/returns_stub/leaders`) |
| 41.7% | R1, all: asks at or below m + c fill the full $100 | `/R1@t_p/usable_all/share_full_100_le_stub` |
| +7.09% | R1, all: archived-price | `/R1@t_p/usable_all/returns_stub/mean_pct` |
| -6.62% | R1, all: floor | `/R1@t_p/usable_all/returns_floor/mean_pct` |
| -7.18% | R1, all: book price | `/R1@t_p/usable_all/returns_book/mean_pct` |
| -0.56 pp | R1, all: book minus floor | `/R1@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-2.56, +1.44] | R1, all: book minus floor, 95% CI | `/R1@t_p/usable_all/returns_book_minus_floor/ci95` |
| 63 (2) | R1, two most active wallets: usable trades (leaders) | `/R1@t_p/usable_G1/n` (`/R1@t_p/usable_G1/returns_stub/leaders`) |
| 14.3% | R1, two most active wallets: asks at or below m + c fill the full $100 | `/R1@t_p/usable_G1/share_full_100_le_stub` |
| +17.38% | R1, two most active wallets: archived-price | `/R1@t_p/usable_G1/returns_stub/mean_pct` |
| -10.71% | R1, two most active wallets: floor | `/R1@t_p/usable_G1/returns_floor/mean_pct` |
| -12.38% | R1, two most active wallets: book price | `/R1@t_p/usable_G1/returns_book/mean_pct` |
| -1.67 pp | R1, two most active wallets: book minus floor | `/R1@t_p/usable_G1/returns_book_minus_floor/mean_pct` |
| 69 (13) | R1, other 13 leaders: usable trades (leaders) | `/R1@t_p/usable_G2/n` (`/R1@t_p/usable_G2/returns_stub/leaders`) |
| 66.7% | R1, other 13 leaders: asks at or below m + c fill the full $100 | `/R1@t_p/usable_G2/share_full_100_le_stub` |
| -2.31% | R1, other 13 leaders: archived-price | `/R1@t_p/usable_G2/returns_stub/mean_pct` |
| -2.88% | R1, other 13 leaders: floor | `/R1@t_p/usable_G2/returns_floor/mean_pct` |
| -2.42% | R1, other 13 leaders: book price | `/R1@t_p/usable_G2/returns_book/mean_pct` |
| +0.46 pp | R1, other 13 leaders: book minus floor | `/R1@t_p/usable_G2/returns_book_minus_floor/mean_pct` |
| 136 (15) | R1 at t + Delta, all: usable trades (leaders) | `/R1@t_plus_delta/usable_all/n` (`/R1@t_plus_delta/usable_all/returns_stub/leaders`) |
| 44.1% | R1 at t + Delta, all: asks at or below m + c fill the full $100 | `/R1@t_plus_delta/usable_all/share_full_100_le_stub` |
| +8.88% | R1 at t + Delta, all: archived-price | `/R1@t_plus_delta/usable_all/returns_stub/mean_pct` |
| -2.18% | R1 at t + Delta, all: floor | `/R1@t_plus_delta/usable_all/returns_floor/mean_pct` |
| -2.89% | R1 at t + Delta, all: book price | `/R1@t_plus_delta/usable_all/returns_book/mean_pct` |
| -0.70 pp | R1 at t + Delta, all: book minus floor | `/R1@t_plus_delta/usable_all/returns_book_minus_floor/mean_pct` |
| [-3.63, +2.23] | R1 at t + Delta, all: book minus floor, 95% CI | `/R1@t_plus_delta/usable_all/returns_book_minus_floor/ci95` |
| 30 (10) | R2, all: usable trades (leaders) | `/R2@t_p/usable_all/n` (`/R2@t_p/usable_all/returns_stub/leaders`) |
| 53.3% | R2, all: asks at or below m + c fill the full $100 | `/R2@t_p/usable_all/share_full_100_le_stub` |
| -11.04% | R2, all: archived-price | `/R2@t_p/usable_all/returns_stub/mean_pct` |
| -14.04% | R2, all: floor | `/R2@t_p/usable_all/returns_floor/mean_pct` |
| -12.81% | R2, all: book price | `/R2@t_p/usable_all/returns_book/mean_pct` |
| +1.23 pp | R2, all: book minus floor | `/R2@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-0.43, +2.88] | R2, all: book minus floor, 95% CI | `/R2@t_p/usable_all/returns_book_minus_floor/ci95` |
| 60 (11) | R3, all: usable trades (leaders) | `/R3@t_p/usable_all/n` (`/R3@t_p/usable_all/returns_stub/leaders`) |
| 45.0% | R3, all: asks at or below m + c fill the full $100 | `/R3@t_p/usable_all/share_full_100_le_stub` |
| -5.96% | R3, all: archived-price | `/R3@t_p/usable_all/returns_stub/mean_pct` |
| -14.84% | R3, all: floor | `/R3@t_p/usable_all/returns_floor/mean_pct` |
| -14.00% | R3, all: book price | `/R3@t_p/usable_all/returns_book/mean_pct` |
| +0.84 pp | R3, all: book minus floor | `/R3@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-0.05, +1.72] | R3, all: book minus floor, 95% CI | `/R3@t_p/usable_all/returns_book_minus_floor/ci95` |
| 60 (11) | R4, all: usable trades (leaders) | `/R4@t_p/usable_all/n` (`/R4@t_p/usable_all/returns_stub/leaders`) |
| 46.7% | R4, all: asks at or below m + c fill the full $100 | `/R4@t_p/usable_all/share_full_100_le_stub` |
| -5.96% | R4, all: archived-price | `/R4@t_p/usable_all/returns_stub/mean_pct` |
| -14.84% | R4, all: floor | `/R4@t_p/usable_all/returns_floor/mean_pct` |
| -13.99% | R4, all: book price | `/R4@t_p/usable_all/returns_book/mean_pct` |
| +0.86 pp | R4, all: book minus floor | `/R4@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-0.02, +1.74] | R4, all: book minus floor, 95% CI | `/R4@t_p/usable_all/returns_book_minus_floor/ci95` |

| value | quantity | field in [`frl_r1_book_check_summary_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary_6h.json) |
|---|---|---|
| 217 (15) | R5, all: usable trades (leaders) | `/R5@t_p/usable_all/n` (`/R5@t_p/usable_all/returns_stub/leaders`) |
| 38.2% | R5, all: asks at or below m + c fill the full $100 | `/R5@t_p/usable_all/share_full_100_le_stub` |
| +7.39% | R5, all: archived-price | `/R5@t_p/usable_all/returns_stub/mean_pct` |
| -5.65% | R5, all: floor | `/R5@t_p/usable_all/returns_floor/mean_pct` |
| -5.67% | R5, all: book price | `/R5@t_p/usable_all/returns_book/mean_pct` |
| -0.03 pp | R5, all: book minus floor | `/R5@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-1.55, +1.49] | R5, all: book minus floor, 95% CI | `/R5@t_p/usable_all/returns_book_minus_floor/ci95` |
| 223 (15) | R6, all: usable trades (leaders) | `/R6@t_p/usable_all/n` (`/R6@t_p/usable_all/returns_stub/leaders`) |
| 39.5% | R6, all: asks at or below m + c fill the full $100 | `/R6@t_p/usable_all/share_full_100_le_stub` |
| +6.76% | R6, all: archived-price | `/R6@t_p/usable_all/returns_stub/mean_pct` |
| -5.92% | R6, all: floor | `/R6@t_p/usable_all/returns_floor/mean_pct` |
| -5.93% | R6, all: book price | `/R6@t_p/usable_all/returns_book/mean_pct` |
| -0.01 pp | R6, all: book minus floor | `/R6@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| [-1.51, +1.49] | R6, all: book minus floor, 95% CI | `/R6@t_p/usable_all/returns_book_minus_floor/ci95` |

### Table E.2 note

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 43.2% | R1 usable books: average price of a $100 buy at or below m + c | `/R1@t_p/usable_all/share_p_book_le_stub` |
| 42.4% | R1 usable books: $100 book price at or below the leader's fill | `/R1@t_p/usable_all/share_p_book_le_leader` |
| 1,329 | copied trades of the two most active wallets (all R1 statuses) | sum of `/R1@t_p/status/G1/*` |

### Table E.3

| value | quantity | field in [`frl_r1_other_buyers_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_other_buyers_summary.json) |
|---|---|---|
| 38 of 1,338 | all, taker legs: trades with another buyer | `/no_usable_book:all/W1:taker_only/with_buyer_legs` of `/no_usable_book:all/trades` |
| 15.8% | all, taker legs: average price at or below m + c | `/no_usable_book:all/W1:taker_only/share_vwap_le_stub` |
| -7.54% | all, taker legs: return at that price | `/no_usable_book:all/W1:taker_only/vwap_returns/mean_pct` |
| +2.77% | all, taker legs: archived-price | `/no_usable_book:all/W1:taker_only/stub_returns_same_trades/mean_pct` |
| -7.63% | all, taker legs: floor | `/no_usable_book:all/W1:taker_only/floor_returns_same_trades/mean_pct` |
| 41 of 1,338 | all, all legs: trades with another buyer | `/no_usable_book:all/W1:all_legs/with_buyer_legs` of `/no_usable_book:all/trades` |
| 19.5% | all, all legs: average price at or below m + c | `/no_usable_book:all/W1:all_legs/share_vwap_le_stub` |
| -4.27% | all, all legs: return at that price | `/no_usable_book:all/W1:all_legs/vwap_returns/mean_pct` |
| +5.28% | all, all legs: archived-price | `/no_usable_book:all/W1:all_legs/stub_returns_same_trades/mean_pct` |
| -6.51% | all, all legs: floor | `/no_usable_book:all/W1:all_legs/floor_returns_same_trades/mean_pct` |
| 32 of 1,266 | two most active wallets, taker legs: trades with another buyer | `/no_usable_book:G1/W1:taker_only/with_buyer_legs` of `/no_usable_book:G1/trades` |
| 3.1% | two most active wallets, taker legs: average price at or below m + c | `/no_usable_book:G1/W1:taker_only/share_vwap_le_stub` |
| -2.93% | two most active wallets, taker legs: return at that price | `/no_usable_book:G1/W1:taker_only/vwap_returns/mean_pct` |
| +9.41% | two most active wallets, taker legs: archived-price | `/no_usable_book:G1/W1:taker_only/stub_returns_same_trades/mean_pct` |
| -2.93% | two most active wallets, taker legs: floor | `/no_usable_book:G1/W1:taker_only/floor_returns_same_trades/mean_pct` |
| 6 of 72 | other 13 leaders, taker legs: trades with another buyer | `/no_usable_book:G2/W1:taker_only/with_buyer_legs` of `/no_usable_book:G2/trades` |
| 83.3% | other 13 leaders, taker legs: average price at or below m + c | `/no_usable_book:G2/W1:taker_only/share_vwap_le_stub` |
| -32.18% | other 13 leaders, taker legs: return at that price | `/no_usable_book:G2/W1:taker_only/vwap_returns/mean_pct` |
| -32.65% | other 13 leaders, taker legs: archived-price | `/no_usable_book:G2/W1:taker_only/stub_returns_same_trades/mean_pct` |
| -32.73% | other 13 leaders, taker legs: floor | `/no_usable_book:G2/W1:taker_only/floor_returns_same_trades/mean_pct` |

### Table E.3 note

| value | quantity | field in [`frl_r1_receipt_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_receipt_check.json) |
|---|---|---|
| Twenty | seeded buyer legs whose receipt matches (status, time, token received) | `/summary/received_at_least_feed_size` |

### Table E.4

| value | quantity | field in [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json) |
|---|---|---|
| 977 | 0-1 hour: trades | sum of `/public_status/holding_band/0-1h/*` |
| 977 | 0-1 hour: outcome proposed before t_p | `/public_status/holding_band/0-1h/proposal_before_entry` |
| 150 | 0-1 hour: trading seen at or after t_p | `/open_status/holding_band/0-1h/open` |
| 0 | 0-1 hour: trading seen, no proposal before t_p | `/a_open_and_no_proposal_before_entry/by_holding_band/0-1h` (0 if absent) |
| 286 | 1-6 hours: trades | sum of `/public_status/holding_band/1-6h/*` |
| 252 | 1-6 hours: outcome proposed before t_p | `/public_status/holding_band/1-6h/proposal_before_entry` |
| 94 | 1-6 hours: trading seen at or after t_p | `/open_status/holding_band/1-6h/open` |
| 26 | 1-6 hours: trading seen, no proposal before t_p | `/a_open_and_no_proposal_before_entry/by_holding_band/1-6h` (0 if absent) |
| 110 | 6-24 hours: trades | sum of `/public_status/holding_band/6-24h/*` |
| 67 | 6-24 hours: outcome proposed before t_p | `/public_status/holding_band/6-24h/proposal_before_entry` |
| 59 | 6-24 hours: trading seen at or after t_p | `/open_status/holding_band/6-24h/open` |
| 43 | 6-24 hours: trading seen, no proposal before t_p | `/a_open_and_no_proposal_before_entry/by_holding_band/6-24h` (0 if absent) |
| 97 | 24+ hours: trades | sum of `/public_status/holding_band/24h+/*` |
| 18 | 24+ hours: outcome proposed before t_p | `/public_status/holding_band/24h+/proposal_before_entry` |
| 97 | 24+ hours: trading seen at or after t_p | `/open_status/holding_band/24h+/open` |
| 79 | 24+ hours: trading seen, no proposal before t_p | `/a_open_and_no_proposal_before_entry/by_holding_band/24h+` (0 if absent) |
| 1,470 | all: trades | `/n` |
| 1,314 | all: outcome proposed before t_p | `/public_status/all/all/proposal_before_entry` |
| 400 | all: trading seen at or after t_p | `/open_status/all/all/open` |
| 148 | all: trading seen, no proposal before t_p | `/a_open_and_no_proposal_before_entry/n` |

### Table E.4 note

| value | quantity | field in [`frl_r1_uma_proposals.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_uma_proposals.json) |
|---|---|---|
| 1,457 | conditions linked to a UMA proposal | count of `/conditions/*` with `linked` and `n_proposals` > 0 |
| 18 | conditions whose first outcome proposal was replaced | count of `/conditions/*` with `earliest_with_outcome/price` != `payout` |

| value | quantity | field in [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json) |
|---|---|---|
| 21 | their trades | `/first_outcome_proposal_differs_from_payout_trades` |
| 1,293 | trades with a proposal before t_p if those count as none | `/proposal_before_entry_first_matches_payout/n` |
| 971 | of the 977 that settle within one hour | `/proposal_before_entry_first_matches_payout/by_holding_band/0-1h` |
| 309 | trades with no visible ask and no later fill | `/open_status/all/all/no_visible_ask_and_no_later_fill` |
| 761 | trades that cannot be verified | `/open_status/all/all/cannot_verify` |
| +3.51% | trading seen, no proposal: leaders' own return | `/a_open_and_no_proposal_before_entry/all/returns_leader/mean_pct` |
| 80 | trading seen, no proposal: usable books | `/a_open_and_no_proposal_before_entry/all/usable_books/n` |
| +6.83% | usable books: archived-price | `/a_open_and_no_proposal_before_entry/all/usable_books/returns_stub/mean_pct` |
| -4.21% | usable books: floor | `/a_open_and_no_proposal_before_entry/all/usable_books/returns_floor/mean_pct` |
| -4.06% | usable books: book price | `/a_open_and_no_proposal_before_entry/all/usable_books/returns_book/mean_pct` |
| 33 | trading seen, no proposal: trades of the two most active wallets | `/a_open_and_no_proposal_before_entry/by_group/G1` |
| 115 | trading seen, no proposal: trades of the other leaders | `/a_open_and_no_proposal_before_entry/by_group/G2` |
| +5.22% | those 115 trades: archived-price | `/a_open_and_no_proposal_before_entry/G2/returns_stub/mean_pct` |
| +2.48% | those 115 trades: floor | `/a_open_and_no_proposal_before_entry/G2/returns_floor/mean_pct` |
| +6.94% | those 115 trades: leaders' own fills | `/a_open_and_no_proposal_before_entry/G2/returns_leader/mean_pct` |
| 63 | those 115 trades: usable books | `/a_open_and_no_proposal_before_entry/G2/usable_books/n` |
| +1.41% | those books: archived-price | `/a_open_and_no_proposal_before_entry/G2/usable_books/returns_stub/mean_pct` |
| +0.79% | those books: floor | `/a_open_and_no_proposal_before_entry/G2/usable_books/returns_floor/mean_pct` |
| +0.99% | those books: book price | `/a_open_and_no_proposal_before_entry/G2/usable_books/returns_book/mean_pct` |
| 96.9% | two most active wallets: trades with a proposal before t_p (1,288 of 1,329) | `/public_status/group/G1/proposal_before_entry` / sum of `/public_status/group/G1/*` |
| 1.5 hours | two most active wallets: median time from the outcome proposal to t_p | minus `/t_prop_minus_t_p_hours/G1/median` (the proposal came first) |
| 1,274 | trades whose proposal came before the leader's own purchase | `/exploratory_proposal_phase/before_leader_buy/n` |
| 1,264 | of these, trades of the two most active wallets | `/exploratory_proposal_phase/before_leader_buy/by_group/G1` |

| value | quantity | field in [`frl_r1_open_status_r6.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_open_status_r6.json) |
|---|---|---|
| 445 | R6 book: of the 761, no ask | `/moves_from_r1/cannot_verify->no_visible_ask_and_no_later_fill` |
| 18 | R6 book: of the 761, trading seen | `/moves_from_r1/cannot_verify->open` |
| 298 | R6 book: still unverifiable | `/open_status/cannot_verify` |
| 296 | R6 book: of these, not captured by the archive | `/cannot_verify_by_book_status/not_captured` |

### Table E.5

| value | quantity | file | field |
|---|---|---|---|
| 102,067,102 | captures, all wallets: scored position-date pairs | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/all_wallets/totals/pairs` |
| 10.4% | captures, all wallets: share in an earlier capture | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/all_wallets/totals/share_seen_before` |
| 29.8% | captures, all wallets: share equal within 1e-6 | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/all_wallets/totals/share_equal_among_seen` |
| 3,221,532 | captures after settlement, all wallets: pairs | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | sum of `/all_wallets/exploratory_difference_bands/capture_after_settlement/*` |
| 97.9% | captures after settlement, all wallets: equal to four decimals | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | (`equal_1e-6` + `within_0.01_cent`) / all, in `/all_wallets/exploratory_difference_bands/capture_after_settlement` |
| 1,520,831 | captures, baseline top-ten wallets: scored position-date pairs | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/published_top_ten/totals/pairs` |
| 2.4% | captures, baseline top-ten wallets: share in an earlier capture | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/published_top_ten/totals/share_seen_before` |
| 72.9% | captures, baseline top-ten wallets: share equal within 1e-6 | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | `/published_top_ten/totals/share_equal_among_seen` |
| 4,551 | captures after settlement, baseline top-ten wallets: pairs | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | sum of `/published_top_ten/exploratory_difference_bands/capture_after_settlement/*` |
| 100.0% | captures after settlement, baseline top-ten wallets: equal to four decimals | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | (`equal_1e-6` + `within_0.01_cent`) / all, in `/published_top_ten/exploratory_difference_bands/capture_after_settlement` |
| 0.340 | rebuilt scores (taker buys): mean daily top-ten Jaccard | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/daily_top_ten_jaccard/mean` |
| 0.250 | rebuilt scores (taker buys): minimum daily Jaccard | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/daily_top_ten_jaccard/minimum` |
| 1,217 | rebuilt scores (taker buys): accepted trades | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/accepted_follows/new` |
| 1,184 | rebuilt scores (taker buys): accepted trades also in baseline | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/accepted_follows/both` |
| +20.61% | rebuilt scores (taker buys): archived-price mean | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/stub/mean_pct` |
| -1.76% | rebuilt scores (taker buys): floor mean | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/floor/mean_pct` |
| 0.645 | rebuilt scores (all fill legs): mean daily top-ten Jaccard | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/daily_top_ten_jaccard/mean` |
| 0.538 | rebuilt scores (all fill legs): minimum daily Jaccard | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/daily_top_ten_jaccard/minimum` |
| 1,417 | rebuilt scores (all fill legs): accepted trades | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/accepted_follows/new` |
| 1,391 | rebuilt scores (all fill legs): accepted trades also in baseline | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/accepted_follows/both` |
| +20.75% | rebuilt scores (all fill legs): archived-price mean | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/stub/mean_pct` |
| -1.01% | rebuilt scores (all fill legs): floor mean | [`frl_r1_rebuild_all_legs_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_all_legs_rerun.json) | `/floor/mean_pct` |
| 0.815 | policy on v2 inputs: mean daily top-ten Jaccard | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/daily_top_ten_jaccard/mean` |
| 0.667 | policy on v2 inputs: minimum daily Jaccard | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/daily_top_ten_jaccard/minimum` |
| 1,410 | policy on v2 inputs: accepted trades | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/accepted_follows/new` |
| 1,394 | policy on v2 inputs: accepted trades also in baseline | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/accepted_follows/both` |
| +21.27% | policy on v2 inputs: archived-price mean | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/stub/mean_pct` |
| -0.68% | policy on v2 inputs: floor mean | [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) | `/floor/mean_pct` |
| 1,052 | v1 and v2 trades: wallets compared | [`frl_r1_v1_v2_keys.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_keys.json) | `/compared_wallets` |
| 8,421,306 | v1 and v2 trades: BUY trades in both on the v1 dates | [`frl_r1_v1_v2_keys.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_keys.json) | `/trade_keys_on_v1_dates/both` |
| 1,049 | v1 and v2 scoring fields: complete wallets | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | `/groups/complete/wallets` |
| 2,752,577 | scoring fields: scored positions in both | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | `/groups/complete/bands/both` |
| 24.5% | average price equal within 1e-6 | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | `/groups/complete/bands/avgPrice_equal_1e-6` / `both` |
| 88.5% | average price within 1 cent | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | (`avgPrice_equal_1e-6` + `within_0.01_cent` + `within_0.05_cent` + `within_0.5_cent` + `within_1_cent`) / `both` |
| 1,325,408 | scored positions in v2 only | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | `/groups/complete/v2_only/n` |
| 56,379 | scored positions in v1 only | [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) | `/groups/complete/v1_only/n` |

### Table E.5 note

| value | quantity | field in [`frl_r1_rerun_leaders.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rerun_leaders.json) |
|---|---|---|
| 1,134 | taker rebuild: accepted trades from the two dominant wallets | `/runs/rebuild_taker/top_two_accepted` |
| 1,217 | taker rebuild: accepted trades | `/runs/rebuild_taker/accepted` |
| 1,329 | v2 inputs: accepted trades from the two dominant wallets | `/runs/v2_inputs/top_two_accepted` |
| 1,410 | v2 inputs: accepted trades | `/runs/v2_inputs/accepted` |

| value | quantity | field in [`frl_r1_rerun_leaders_all_legs.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rerun_leaders_all_legs.json) |
|---|---|---|
| 1,329 | all-legs rebuild: accepted trades from the two dominant wallets | `/runs/rebuild_all_legs/top_two_accepted` |
| 1,417 | all-legs rebuild: accepted trades | `/runs/rebuild_all_legs/accepted` |

| value | quantity | field in [`frl_r1_v1_v2_bands.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_bands.json) |
|---|---|---|
| 3 | wallets that v1 marks incomplete | `/groups/incomplete/wallets` |
| 61.6% | v2-only positions that are losses | `/groups/complete/v2_only/lost` / `n` |
| 24.0% | v2-only positions settled but not yet redeemed | `/groups/complete/v2_only/status_REDEEMABLE` / `n` |
| 0.127 | mean Brier term of the v2-only positions | `/groups/complete/v2_only/sum_brier` / `n` |
| 0.135 | mean Brier term of the positions in both | `/groups/complete/both_v2_rows/sum_brier` / `n` |

| value | quantity | field in [`frl_r1_v1_v2_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_rerun.json) |
|---|---|---|
| 13 | v2 inputs: days with the same top ten as baseline (13 of 60) | `/daily_top_ten_jaccard/days_identical` |

### Supplementary diagnostics

| value | quantity | field in [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) |
|---|---|---|
| 11.4% | average price of a $100 buy at or below m + c, share of all observed books (57 of 499) | `/R1@t_p/usable_all/share_p_book_le_stub` x `n` / observed books |
| 55 of the 132 | usable books whose asks at or below m + c fill the full $100 | `/R1@t_p/usable_all/share_full_100_le_stub` x `n` of `/R1@t_p/usable_all/n` |
| 57 of the 132 | usable books whose $100 average price is at or below m + c | `/R1@t_p/usable_all/share_p_book_le_stub` x `n` of `/R1@t_p/usable_all/n` |
| 14.3 | usable books: book price below the archived-price return (pp) | minus `/R1@t_p/usable_all/returns_book_minus_stub/mean_pct` |
| 0.84 | R3: book price above the floor (pp) | `/R3@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| 8.05 | R3: book price below the archived-price return (pp) | minus `/R3@t_p/usable_all/returns_book_minus_stub/mean_pct` |
| 426 | two dominant wallets: observed books | sum of `/R1@t_p/status/G1/{empty_ask_side,thin,usable}` |
| 2.1% | two dominant wallets: average price of a $100 buy at or below m + c (9 of 426) | `/R1@t_p/usable_G1/share_p_book_le_stub` x `n` / observed books of G1 |
| 69 of the 141 | other 13 leaders: usable books, of their trades | `/R1@t_p/usable_G2/n` of the sum of `/R1@t_p/status/G2/*` |

| value | quantity | field in [`frl_r1_midrange_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midrange_summary.json) |
|---|---|---|
| 36 | midrange rule, Days 1-150: followed leaders | `/arms/prospective150/midrange_brier/leaders` |
| 149 | midrange rule, historical: followed leaders | `/arms/historical/midrange_brier/leaders` |
| 38.55 | midrange rule, historical: effective number of leaders (G_HHI) | `/arms/historical/midrange_brier/effective_hhi` |

| value | quantity | field in [`analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json`](analysis/metrics_v2/l2_entry_book_20261130/l2_entry_book_audit_20261130.json) |
|---|---|---|
| 18 of the 26 | World Cup collector: trades with no ask at t_p, of the trades that it covers | `/variants/observation_t_p\|both_clocks\|60s/aligned_follows` minus `/variants/observation_t_p\|both_clocks\|60s/with_any_ask`, of `/variants/observation_t_p\|both_clocks\|60s/aligned_follows` |

### Related quantities from core backtest outputs

| value | quantity | field in [`analysis/metrics_v2/leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json) |
|---|---|---|
| 11 | Section 2.2: Days 61-150 wallets that generated copies | `/prospective_150_baseline_diagnostics/prospective_days_61_150/baseline/leaders` |
| 1.20 | Section 2.2: Days 61-150 effective number of leaders (G_HHI) | `/prospective_150_baseline_diagnostics/prospective_days_61_150/baseline/effective_hhi` |
| 91.50% | Section 4.2: Days 1-150 share of follows from the two most active wallets | `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/top_2_share` |
| 17 | Section 4.2: Days 1-150 leaders without those two | `/prospective_150_baseline_diagnostics/prospective_days_1_150/floors/leader_fill_floor/summary/drop_top_two/leaders` |
| -7.96% | Section 4.2: their floored mean | `/prospective_150_baseline_diagnostics/prospective_days_1_150/floors/leader_fill_floor/summary/drop_top_two/mean_pct` |
| +4.17% | Section 4.2: their archived-price mean | `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/drop_top_two/mean_pct` |
| +15.52% | Section 4.2: Days 1-150 archived-price mean with the two wallets | `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/mean_pct` |
| 276 | Table 4 note: Days 1-150 trades without the two most active wallets | `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/drop_top_two/n` |
| [-8.45, +16.80] | Table 4 note: their archived-price mean, 95% CI | `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/drop_top_two/ci95` |
| [-19.65, +3.73] | Table 4 note: their floored mean, 95% CI | `/prospective_150_baseline_diagnostics/prospective_days_1_150/floors/leader_fill_floor/summary/drop_top_two/ci95` |

| value | quantity | field in [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) |
|---|---|---|
| +3.84% | Section 4.1: Days 1-60 without the two most active wallets, return at the leaders' own fills | `/arms/prospective_days_1_60/leader_own_return_same_events/drop_top_two/mean_pct` |
| 8 | Section 4.1: Days 1-60 leaders with a positive floored mean | `/arms/prospective_days_1_60/floors/leader_fill_floor/summary/positive_leaders` |
| 7 | Section 4.1: Days 1-60 leaders with a negative floored mean | `/arms/prospective_days_1_60/floors/leader_fill_floor/summary/negative_leaders` |
| 30 | Table 3 note: historical, leaders with a positive floored mean | `/arms/historical/floors/leader_fill_floor/summary/positive_leaders` |
| 65 | Table 3 note: historical, leaders with a negative floored mean | `/arms/historical/floors/leader_fill_floor/summary/negative_leaders` |
| p<0.001 | Table 3 note: historical, exact two-sided sign test across leaders, floored | `/arms/historical/floors/leader_fill_floor/summary/leader_sign_test_p` |
| 32 | Table 3 note: historical, leaders with a positive archived-price mean | `/arms/historical/baseline/positive_leaders` |
| 63 | Table 3 note: historical, leaders with a negative archived-price mean | `/arms/historical/baseline/negative_leaders` |
| p=0.002 | Table 3 note: historical, exact two-sided sign test across leaders, archived-price | `/arms/historical/baseline/leader_sign_test_p` |
| 8 | Table 3 note: Days 1-60, leaders with a positive floored mean | `/arms/prospective_days_1_60/floors/leader_fill_floor/summary/positive_leaders` |
| 7 | Table 3 note: Days 1-60, leaders with a negative floored mean | `/arms/prospective_days_1_60/floors/leader_fill_floor/summary/negative_leaders` |
| p=1.00 | Table 3 note: Days 1-60, exact two-sided sign test across leaders, floored | `/arms/prospective_days_1_60/floors/leader_fill_floor/summary/leader_sign_test_p` |
| 11 | Table 3 note: Days 1-60, leaders with a positive archived-price mean | `/arms/prospective_days_1_60/baseline/positive_leaders` |
| 4 | Table 3 note: Days 1-60, leaders with a negative archived-price mean | `/arms/prospective_days_1_60/baseline/negative_leaders` |
| p=0.12 | Table 3 note: Days 1-60, exact two-sided sign test across leaders, archived-price | `/arms/prospective_days_1_60/baseline/leader_sign_test_p` |

### Statements in words

| value | quantity | file | field |
|---|---|---|---|
| 2.98 | Abstract: Days 1-60 archived-price mean over the leaders' own mean ('about three times') | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | `/arms/prospective_days_1_60/baseline/mean_pct` / `/arms/prospective_days_1_60/leader_own_return_same_events/mean_pct` |
| 90.41% | Abstract: Days 1-60 trades of the two most active wallets ('most copied trades') | [`analysis/metrics_v2/leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json) | `/prospective_150_baseline_diagnostics/prospective_days_1_60_expansion_store/baseline/top_2_share` |
| 95.1% | Abstract: purchases of the two most active wallets made after an outcome proposal ('they mainly bought ... after an outcome had been proposed'; 1,264 of 1,329) | [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json) | `/exploratory_proposal_phase/before_leader_buy/by_group/G1` / sum of `/public_status/group/G1/*` |
| 0.976 | Abstract: mean purchase price of the two most active wallets ('near-certain contracts') | [`frl_r1_book_check_records.json.gz`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_records.json.gz) | mean of `leader_price` over `records` with `group` G1 |
| 9.0% | Abstract and Section 6: trades with a timely book that offered a $100 purchase ('Only 132 of these trades'; 132 of 1,470) | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/usable_all/n` / `/n` of `frl_r1_entry_timing_summary.json` |
| -0.56 pp | Abstract, Introduction, Section 3, and Conclusion: book price minus the floor on the usable books ('about the floored return') | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/usable_all/returns_book_minus_floor/mean_pct` |
| -14.26 pp | Abstract, Introduction, and Conclusion: book price minus the archived-price return on the usable books ('not the archived-price return') | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/usable_all/returns_book_minus_stub/mean_pct` |
| 96.5% | Section 6: observed books without $100 offered that show no ask ('most other observed books showed no ask'; 354 of 367) | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/status/all/empty_ask_side` / (observed books - `usable`) |
| +0.09 pp | Section 3: return at the other buyers' average price minus the floor, all trades without a usable book, taker legs ('prices that give about the floored return') | [`frl_r1_other_buyers_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_other_buyers_summary.json) | `/no_usable_book:all/W1:taker_only/vwap_returns/mean_pct` - `floor_returns_same_trades/mean_pct` |
| 94.8% | Section 4.2: share of the Days 1-150 baseline archived-price mean that midrange scoring removes ('most of the archived-price gain'; +0.80% against +15.52%) | [`frl_r1_midrange_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_midrange_summary.json) | 1 - `/arms/prospective150/midrange_brier/stub_mean_pct` / `/prospective_150_baseline_diagnostics/prospective_days_1_150/baseline/mean_pct` of `../leader_price_floor_cases_20261119.json` |
| 0.47 | Table E.2 note: median of the $100 book price minus m + c on the R1 usable books ('about half a cent'; cents) | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/usable_all/median_p_book_minus_stub_cents` |
| 97.9% | Section 2.1: daily snapshots between settlement and T_d that equal the scored price to four decimals ('nearly always match') | [`frl_r1_capture_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_capture_check.json) | (`equal_1e-6` + `within_0.01_cent`) / all, in `/all_wallets/exploratory_difference_bands/capture_after_settlement` |
| 22.37 and 21.75 (baseline 21.11) | Section 2.1: archived-price minus floor of the taker and all-legs rebuilds against the baseline run ('keep ... the price-rule gap'; pp) | [`frl_r1_rebuild_taker_rerun.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_rebuild_taker_rerun.json) | `/stub/mean_pct` - `/floor/mean_pct` of `frl_r1_rebuild_taker_rerun.json` and `frl_r1_rebuild_all_legs_rerun.json`; baseline from `../leader_price_floor_primary_20261119.json` |
| 1.9% | Section 3: condition records that fail reference checks ('about 2%'; 18,539 of 993,381) | [`analysis/metrics_v2/condition_legacy_exclusion_audit.json`](analysis/metrics_v2/condition_legacy_exclusion_audit.json) | `/unusable_records` / `/records` |
| 47 of 60 | Table 2 note: days on which wallet-close re-ranking changes the top-ten set or order ('most days') | [`analysis/metrics_v2/rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json`](analysis/metrics_v2/rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json) | `/days_with_changed_top10_order_or_set` of `/n_days` |
| 66.5% | Section 3: Days 1-60 trades that settle within one hour of t_p ('two-thirds') | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | `/arms/prospective_days_1_60/by_holding_time/0/pct_of_follows` |
| 99.1% | Section 3: of those, trades that pay out ('nearly all') | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | `/arms/prospective_days_1_60/by_holding_time/0/pct_paying_out` |
| 99.2% | Section 3: of the books with no ask, books of the two most active wallets ('nearly all'; 351 of 354) | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | `/R1@t_p/status/G1/empty_ask_side` / `/R1@t_p/status/all/empty_ask_side` |
| 1,100 against 499 | Section 3: observed books with snapshots up to six hours old (R6), against 30 minutes (R1) ('more books') | [`frl_r1_book_check_summary_6h.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary_6h.json) | observed books of `/R6@t_p/status/all` against those of `/R1@t_p/status/all` in `frl_r1_book_check_summary.json` |
| 82.9% | Section 3 and Table E.4 note: share of the archived-price minus floor gap on the 148 entries from the two most active wallets ('most of that gap') | [`frl_r1_entry_timing_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_entry_timing_summary.json) | `n` x (archived - floor) of `/a_open_and_no_proposal_before_entry/G1`, over the same for `/all` |
| floor [-2.12, +0.96] and [-2.95, +1.79]; archived [+18.03, +23.02] and [+8.27, +32.78] | Table 3 note: Days 1-60 intervals clustered by condition and by entry week ('the same conclusions'; Online Supplement Table S7) | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | `/arms/prospective_days_1_60/alternative_clustering/{condition,entry_week}/{leader_fill_floor,baseline}/ci95` |
| 20.19 of 21.11 | Section 4.1: points of the Days 1-60 gap between the price rules from the two most active wallets ('about 20 of the 21 percentage points') | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | pooled gap minus (`/arms/prospective_days_1_60/baseline/drop_top_two/n` / `n`) x the gap without the two wallets |
| 57.3% | Section 4.1: share of the historical floored mean from prices below $0.01 ('more than half') | [`analysis/metrics_v2/leader_price_floor_primary_20261119.json`](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | `/arms/historical/boundary_price_contribution/leader_fill_floor/below_0_01/contribution_to_full_mean_pp` / `/arms/historical/floors/leader_fill_floor/summary/mean_pct` |
| 14 of 19 | Section 4.2: Days 1-150 leaders with a negative floored mean ('most of its leaders lose') | [`analysis/metrics_v2/leader_price_floor_cases_20261119.json`](analysis/metrics_v2/leader_price_floor_cases_20261119.json) | `/cases/793/floors/leader_fill_floor/summary/negative_leaders` of `leaders` |
| 4 of 4 | Table E.1 note: World Cup trades on which the collector and the archive agree ('they agree') | [`frl_r1_world_cup_cross_check.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_world_cup_cross_check.json) | `/R1@t_p/counts/both_no_ask` + `best_ask_equal`, of `both_observed` |
| 94.6% | Table E.5 note: v2-only positions held by the 50 wallets with the most, over all compared wallets ('about 50 very active wallets') | [`frl_r1_v1_v2_keys.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_v1_v2_keys.json) | top 50 of `/per_wallet/*/scored_positions/v2_only` / their sum |
| 6 of 6 | Table E.2: other rules under which the book price is closer to the floor than to the archived price (R1 at t + Delta, R2-R6) | [`frl_r1_book_check_summary.json`](analysis/metrics_v2/frl_r1_book_check_20261202/frl_r1_book_check_summary.json) | \|`returns_book_minus_floor`\| < \|`returns_book_minus_stub`\| for R1 at t + Delta, R2, R3, and R4 in `frl_r1_book_check_summary.json` and R5 and R6 in `frl_r1_book_check_summary_6h.json` |

### Not package outputs

- The 30-minute limit of rule R1 (Appendix E: 99% of the gaps between two snapshots of a token were
  shorter than 28 minutes) was calibrated on one hour before Day 1 (2026-05-15T12), read before any
  trade of the study: the 99th percentile of the gap between two book snapshots of the same token was
  1,672 s. That hour is not in the data archive, so no run recomputes the stored reading,
  [`calibration_probe_2026-05-15T12.json`](analysis/metrics_v2/frl_r1_book_check_20261202/calibration_probe_2026-05-15T12.json), which is
  the source of its row under Appendix E text.
- The rule parameters (the snapshot ages of rules R1-R6: 30 minutes, 60 s, 300 s, two hours, and six
  hours; the \$100 purchase; the five-minute window for other buyers) are set in
  `analysis/studies/d1_rebuild/frl_r1_book_check.py` (`RULES`, `EXTRA_RULES`, `STAKE`) and
  `analysis/studies/d1_rebuild/frl_r1_other_buyers.py` (`WINDOWS`).
