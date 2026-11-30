# FRL Results Index (`frl-v1`)

Open the reference JSONs to check a result without running the backtest. To
regenerate them from the frozen data, follow the [README](README.md). The
output paths below are the same under `reproduced/analysis/metrics_v2/`.

### Start with the headline results

- **Same 1,470 follows, different price rule:** In [the primary result](analysis/metrics_v2/leader_price_floor_primary_20261119.json),
  go to `arms.prospective_days_1_60`. Compare `baseline.mean_pct` (+20.53%)
  with `floors.leader_fill_floor.summary.mean_pct` (-0.58%). This is fixed-event
  repricing, not an executable-quote test.
- **The leaders' own return on the same follows:** In the same block,
  `leader_own_return_same_events.mean_pct` (+6.89%) holds each copied leader
  purchase to settlement at the leader's recorded fill. The stub credits the
  delayed follower with about three times this return.
- **Grid counts:** In [the case summaries](analysis/metrics_v2/leader_price_floor_cases_20261119.json),
  `overview` separates the historical, 60-, 120-, and 150-day windows.
  `mean_above_zero` counts positive point estimates; `ci95_above_zero` counts
  intervals wholly above zero. The 1,030 cases exclude views of existing cases.

## Main Article and In-Article Appendix Tables

| FRL item | Reference output | Long-draft number |
|---|---|---|
| Table 1: Four-clock requirements | Protocol definitions in FRL Section 2.1; no empirical table | Table 1 |
| Table 2: Settlement-clock substitution after ranking | [Paired candidate audit](analysis/metrics_v2/rsos_investigations_20261025/investigation_a1_backfilled_candidate_clock.json) and [price-rule summaries](analysis/metrics_v2/leader_price_floor_a1_clock_20261119.json) | Table 4 |
| Table 3: Event and leader return summaries | [Primary price-rule results](analysis/metrics_v2/leader_price_floor_primary_20261119.json), [concentration](analysis/metrics_v2/oos_condition_map_sqlite_60d/concentration_temporal_audit.json), and [leader inference](analysis/metrics_v2/leader_inference_audit_60d.json) | Table 5 |
| Table 4: Leader-identification grid | [Case summaries](analysis/metrics_v2/leader_price_floor_cases_20261119.json) and [selection funnel](analysis/metrics_v2/methods_expansion_20261112/d2_leader_identification_funnel.json) | Table 6 |
| Table 5: Follow caps, price gates, and delays | [Case summaries](analysis/metrics_v2/leader_price_floor_cases_20261119.json), [follow caps](analysis/metrics_v2/methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json), and [execution grid](analysis/metrics_v2/methods_expansion_20261112/d4_execution_stage_grid.json) | Table 7 |
| Table A.1: Frozen baseline samples | [Historical summary](analysis/metrics_v2/historical_condition_map_sqlite/complete_wallets_summary.json), [Days 1-60 summary](analysis/metrics_v2/oos_condition_map_sqlite_60d/complete_wallets_summary.json), and [policy freeze](analysis/metrics_v2/policy_freeze_20260522.json) | Table 2 |
| Table A.2: 24-case validator conformance | [Case verdicts](analysis/metrics_v2/schema_baseline_20261024.json) and [validation totals](analysis/metrics_v2/protocol_validation_20261024.json) | Table 3 |
| Table A.3: Candidate first-exit accounting | [Validation replay](analysis/metrics_v2/protocol_validation_20261024.json) | — |
| Table B.1: Days 1-60 holding-time partition | [Primary price-rule results](analysis/metrics_v2/leader_price_floor_primary_20261119.json) | — |
| Table C.1: Fixed-event reaction-delay sensitivity | [Floored delay audit](analysis/metrics_v2/leader_price_floor_delay_60d_20261119.json) and [stub delay audit](analysis/metrics_v2/wi212_latency_decay_audit_60d.json) | — |

Table 2 compares two cap paths among candidates with a classified decision
under both clocks. It does not report end-to-end policy returns. For the full
policies, use the [reranking output](analysis/metrics_v2/leader_price_floor_a2_wallet_clock_20261119.json)
and Section 3 of the letter.

## Electronic Supplementary Material Tables (`Tables S1-S13`)

| Supplement item | Reference artifact(s) under `analysis/metrics_v2/` | Reproduction module |
|---|---|---|
| Table S1 (Random-pool matched & standardized contrasts) | `leader_price_floor_primary_20261119.json`; `condition_map_matched_pool_contrast_complete_random.json`; `condition_map_matched_pool_contrast_all_random.json`; `random_condition_map_sqlite/complete_wallets_summary.json`; `random_condition_map_sqlite/all_wallets_sensitivity_summary.json` | `reproduce_copy_trading.py`; `copy_trading_repro_numeric.py` |
| Table S2 (Split-half Brier rank persistence) | `persistence_reanalysis_20261114/wi210_persistence_style_audit.json`; `persistence_reanalysis_20261114/wi210_persistence_style_audit_min10.json`; `persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-04-01_min10.json`; `persistence_reanalysis_20261114/wi210_persistence_style_audit_split_2025-10-01_min10.json` | `reproduce_copy_trading.py`; `copy_trading_repro_numeric.py` |
| Table S3 (Synthetic prevalence-by-edge crossing grid) | `wi207_breakeven_prevalence_grid.json`; `wi207_breakeven_prevalence_grid_audit.json` | `copy_trading_repro_numeric.py` |
| Table S4 (Symmetric price-support bands & holding horizons) | `leader_price_floor_primary_20261119.json`; `leader_price_floor_cases_20261119.json`; `historical_condition_map_sqlite/complete_wallets_summary.json`; `oos_condition_map_sqlite_60d/complete_wallets_summary.json` | `reproduce_copy_trading.py`; `copy_trading_repro_numeric.py`; `copy_trading_repro_expansion.py` |
| Table S5 (Bootstrap dominant-leader inclusion) | `leader_price_floor_primary_20261119.json`; `reviewer_revision_audit_20260726.json` | `copy_trading_repro_numeric.py` |
| Table S6 (18 invalid contract test cases) | `protocol_validation_20261024.json`; `schema_baseline_20261024.json` | `copy_trading_repro_audits.py`; `copy_trading_repro_numeric.py` |
| Table S7 (Condition- and entry-week-clustered CIs) | `leader_price_floor_primary_20261119.json`; `protocol_validation_20261024.json` | `copy_trading_repro_numeric.py`; `copy_trading_repro_audits.py` |
| Table S8 (Negative average-position-price sensitivity) | `scoring_source_semantics_20261024.json` | `copy_trading_repro_numeric.py` |
| Table S9 (Expanded Stage 1 ranking grid) | `leader_price_floor_cases_20261119.json`; `methods_expansion_20261112/d2_leader_identification_funnel.json`; `methods_expansion_20261112/QUOTE_COVERAGE_DIAGNOSTICS.json`; `methods_expansion_20261112/d5_daily_leaderboard_churn_166d.json` | `reproduce_copy_trading.py`; `copy_trading_repro_expansion.py` |
| Table S10 (Within-spell follow-order decay & horizons) | `leader_price_floor_cases_20261119.json`; `methods_expansion_20261112/d3_bounded_horizon_first_m_trades.json` | `reproduce_copy_trading.py`; `copy_trading_repro_expansion.py` |
| Table S11 (End-to-end delay grid & price gates) | `leader_price_floor_cases_20261119.json`; `methods_expansion_20261112/d4_execution_stage_grid.json` | `reproduce_copy_trading.py`; `copy_trading_repro_expansion.py` |
| Table S12 (Longitudinal calendar & 30-day block windows) | `leader_price_floor_cases_20261119.json`; `methods_expansion_20261112/d1_extended_oos_120d_150d_summary.json` | `reproduce_copy_trading.py`; `copy_trading_repro_expansion.py` |
| Table S13 (Cumulative 30/60/90/120/150-day checkpoints) | `leader_price_floor_cases_20261119.json`; `methods_expansion_20261114/d1_cumulative_checkpoints.json` | `copy_trading_repro_expansion.py` |

## Figures (`Figures 1-3` and `Figures S1-S2`)

All figures live in `docs/research/paper_copy_trading/submission/figures/` (as
`.pdf`, `.png`, and `.sources.json`) and are regenerated by
`docs/research/paper_copy_trading/submission/figures/scripts/make_corrected_figures.py`:

| Paper figure | File stem | Input artifact(s) under `analysis/metrics_v2/` |
|---|---|---|
| Figure 1 | `fig_policy_timeline` | Schematic protocol diagram (no empirical JSON input) |
| Figure 2 | `fig_methods_demonstration` | `leader_price_floor_primary_20261119.json`; `reviewer_revision_audit_20260726.json`; `historical_condition_map_sqlite/complete_wallets_ledger.json.gz`; `oos_condition_map_sqlite_60d/complete_wallets_ledger.json.gz`; `wi213_leaderboard_transfer_audit_60d.json` |
| Figure 3 | `fig_protocol_diagnostics` | `leader_price_floor_primary_20261119.json`; `condition_map_matched_pool_contrast_complete_random.json`; `condition_map_matched_pool_contrast_all_random.json`; `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` |
| Figure S1 | `fig_corrected_persistence` | `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` |
| Figure S2 | `fig_corrected_breakeven_grid` | `wi207_breakeven_prevalence_grid.json`; `wi207_breakeven_prevalence_grid_audit.json` |

The article's Figures 1-3 are `frl/Figure_1` to `frl/Figure_3`. They are rendered by
`scripts/make_frl_figures.py` from the same inputs and loaders as `fig_policy_timeline`,
`fig_methods_demonstration`, and `fig_protocol_diagnostics`; only the layout, type size,
titles, and legends differ. Each `.sources.json` records both scripts and the input hashes.

## Prose-Only Section and Validation Audit Sources

The following JSON files back prose numbers in sections whose results are not
tabulated in a separate numbered table:

| Paper / supplement section | Reference artifact(s) under `analysis/metrics_v2/` | Reproduction module |
|---|---|---|
| Section 3, Appendix A & Supplement S6: condition exclusions, Gamma clock fallbacks, and snapshot accounting | `condition_resolution_map_v2_summary.json`; `condition_legacy_exclusion_audit.json`; `wi213_leaderboard_transfer_audit_60d.json` | `copy_trading_repro_audits.py`; `copy_trading_repro_numeric.py` |
| Section 3 & Appendix A: 1,470-event source audit, 15 trade receipts, 30 settlement checks, and wallet-clock reranking | `protocol_full_panel_20261024.json`; `chain_reference_20261024.json`; `candidate_clock_20261025/candidate_clock_chain_20261025.json`; `rsos_investigations_20261025/investigation_a2_wallet_clock_reranking.json`; `leader_price_floor_a2_wallet_clock_20261119.json` | `copy_trading_repro_audits.py`; `copy_trading_repro_clocks.py` |
| Appendix A & Supplement S5/S8: follow-cap suppression, first-exit ledger reconciliation, and ranking-input sensitivity | `follow_cap_binding_audit_20260726.json`; `protocol_validation_20261024.json`; `scoring_source_semantics_20261024.json` | `copy_trading_repro_audits.py`; `copy_trading_repro_numeric.py` |
| Appendix B & Supplement S4: holding horizons, support, alternative premiums, and the two dominant leaders | `leader_price_floor_primary_20261119.json`; `leader_price_floor_cases_20261119.json`; `historical_oos_leader_audit_60d.json` | `copy_trading_repro_numeric.py`; `copy_trading_repro_expansion.py` |
| Appendix C & Supplement S1/S2: fixed-event delays, comparison pool, and persistence | `leader_price_floor_delay_60d_20261119.json`; `wi212_latency_decay_audit_60d.json`; `leader_price_floor_primary_20261119.json`; `persistence_reanalysis_20261114/wi210_persistence_style_audit.json` | `copy_trading_repro_audits.py`; `copy_trading_repro_numeric.py` |
| Appendix D & Supplement S12/S13: block and cumulative results | `methods_expansion_20261112/d1_extended_oos_120d_150d_summary.json`; `methods_expansion_20261114/d1_cumulative_checkpoints.json`; `leader_price_floor_cases_20261119.json` | `copy_trading_repro_expansion.py` |

## Auxiliary Immutability and Diagnostic Artifacts

The following files under `analysis/metrics_v2/` are retained as auxiliary
verification or immutability records rather than direct table-cell sources:

- `public_chain_recheck_fresh_20261024.json` and `candidate_clock_20261025/candidate_clock_reference_sample_20261025.json`: Cached on-chain Polygon receipt and `ConditionResolution` verification records for Appendix A.
- `candidate_clock_20261025/independent_candidate_check_20261025.json`: Independent recalculation check for the execution-path candidate-clock audit.
- `methods_expansion_20261112/ENTITY_EXCLUSIONS.json`, `methods_expansion_20261112/MIGRATION_DATA_QUALITY.json`, and `methods_expansion_20261112/VERIFICATION_SUMMARY.json`: Protocol-contract entity exclusion record (`2` non-user addresses), v1-to-v2 data-quality audit, and sensitivity-grid verification summary.
- `wi210_persistence_style_audit.json`, `wi210_persistence_style_audit_min10.json`, `wi210_persistence_style_audit_split_2025-04-01_min10.json`, and `wi210_persistence_style_audit_split_2025-10-01_min10.json` (top-level): Earlier July snapshot retained as a protected input. The FRL results in Section 4.1, Table S2, Figure 3, and Figure S1 use the condition-map rerun in `persistence_reanalysis_20261114/`.
- `wi208_rtl_component_isolation.json` and `oos_condition_map_sqlite_60d/coverage_sensitivity_comparison.json`: Diagnostic timing-isolation and 60-day coverage sensitivity records.
