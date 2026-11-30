# When Copiers Seem to Beat the Leaders: Archived Prices and Copy-Trading Backtests on Polymarket

Replication package for the Finance Research Letters manuscript by Silviu
Burz, Costin-Gabriel Chiru, and Traian Rebedea. Use the
[frl-v1 release](https://github.com/silviuburz/polymarket-copy-trading-audit/releases/tag/frl-v1)
for both the code and the frozen data. The replay reproduces numbers and
figures offline; it does not recollect source data or rebuild the manuscript.

- **Check a result without downloading the data:** Start with the
  [FRL results index](RESULTS_INDEX.md). It maps Tables 1-5, A.1-A.3, B.1, C.1,
  and S1-S13, and Figures 1-3 and S1-S2 to their numerical outputs.
- **Look up an input:** [DATA_DICTIONARY.md](DATA_DICTIONARY.md) describes the
  frozen files, fields, and units.

With the Python dependencies installed, run the following command from the
checkout root to check the archive-price-stub returns and leader summaries
directly from the checked-in ledgers, without downloading the data ZIP:

```bash
python tools/verify_copy_trading_results.py --out validation/primary_ledger.json
```

This quick check does not replace the full floor-price and sensitivity replay.

## Full offline reproduction from frozen inputs

**System requirements:** Python 3.12 (reference run: Python 3.12.3 on Ubuntu 24.04 x86_64), at least 20 GiB of free disk space (the runner enforces a 15-GiB free-disk reserve plus working output), and roughly 1-2 hours of wall time. No API keys, network access, or database server are needed.

1. Download [polymarket-copy-trading-data.zip](https://github.com/silviuburz/polymarket-copy-trading-audit/releases/download/frl-v1/polymarket-copy-trading-data.zip)
   from `frl-v1`. Compare its SHA-256 with the value below (`sha256sum` on
   Linux or `Get-FileHash -Algorithm SHA256` in PowerShell). Extract it outside
   the checkout. Use the full path to the extracted `polymarket-copy-trading-data`
   directory containing `input_manifest.json` in place of `DATA_DIR`.
2. Check out the release and run from the checkout root:

```bash
git clone --branch frl-v1 --single-branch https://github.com/silviuburz/polymarket-copy-trading-audit.git
cd polymarket-copy-trading-audit
python -m pip install -r requirements-lock.txt
python tools/reproduce_copy_trading.py --data-root "DATA_DIR" --out reproduced
```

**Useful to know:** The output directory `reproduced` must be new and separate from `DATA_DIR`.
Progress is written to `reproduced/reproduction.log`.

**Archive SHA-256:** `bfe5a9c1fd292e4874ff3e4c66f7e8e91cca52e9395c5863f6054e9fd1222356`
(`1,039,964,039` bytes). The `frl-v1` ZIP repackages the same 67 frozen
inputs, not a new data release from the APIs. The manifest SHA-256 is
`d6adb22c18cd3618c74d39cf8022b75ab0ca33aab97ff2a5204d414f3ee5d569`.
The runner verifies the extracted input files against that manifest.

## Results and figure mapping

| Output | Location |
|---|---|
| Recomputed numerical JSON summaries, including cumulative 30/60/90/120/150-day checkpoints | `reproduced/analysis/metrics_v2` |
| Five figures (`fig_policy_timeline`, `fig_methods_demonstration`, and `fig_protocol_diagnostics` hold the plotted values of Figs. 1-3; `fig_corrected_persistence` = Fig. S1, `fig_corrected_breakeven_grid` = Fig. S2), each as PNG, PDF and `.sources.json` | `reproduced/figures` |
| Per-component numerical verification reports against checked-in reference JSONs | `reproduced/verification/*_frozen_reference.json` |
| Completion, environment and file fingerprints | `reproduced/reproduction_report.json` |

A successful full run reports `"complete_reproduction": true`.
Missing inputs, hash mismatches and failed numerical checks stop the run.
Diagnostic subsets are not complete reproductions.

The article's Figures 1-3 show the same plotted values in the 6.5-inch article
layout. Reference copies are in `docs/research/paper_copy_trading/submission/figures/frl/`.
To render them from a full run:

```bash
python docs/research/paper_copy_trading/submission/figures/scripts/make_frl_figures.py --metrics-dir reproduced/analysis/metrics_v2 --out-dir reproduced/figures/frl
```

## Software tests (no data archive needed)

```bash
python -m pytest -q -p no:cacheprovider
```

These tests use synthetic fixtures and run offline in a few seconds without the
external input archive.

## Computational scope (what is recomputed vs. taken as given)

- **Recomputed offline:** All accepted-event fills (both under the leader-price floor `max(m + c, p_leader)` and the naive public-price stub `m + c`), per-event returns, support-band, holding-horizon, and zero-premium summaries, leader-clustered and equal-leader intervals, bootstrap inclusion shares, matched/standardized random-pool contrasts, split-half persistence correlations, synthetic breakeven crossings, 24-case validator verdicts, source-reference and cached JSON-RPC receipt checks, candidate-clock paths and wallet-clock re-ranking, all Stage 1 / Stage 2 / bounded-horizon / churn / cumulative 150-day expansion grids (1,030 policy cases), and all five figures.
- **Verified against declared inputs rather than recaptured from live APIs:** Frozen normalized trade, position, price-history, condition-resolution, and cached Polygon JSON-RPC inputs (live Polymarket v1 endpoints were retired in November 2026), declared protocol dates/parameters (`policy_freeze_20260522.json`), pre-tabulated raw-field join counters in scoring diagnostics, and endpoint-component accounting totals.

## Input format, verification records, and repository layout

The archive manifest lists each file's role, size and SHA-256. Column orders,
schemas, units and fixed parameters are defined in the
[machine contract](tools/copy_trading_reproduction_contract.json).
Keep files, identifiers and row order unchanged. Times are UTC epoch seconds
(expansion `day` values are UTC epoch-day indices); prices and payouts are USDC
per binary share, returns are percent, and interval differences are percentage
points.

Checked-in summaries under `analysis/metrics_v2/` are comparison references
only (never calculation inputs during `reproduce_copy_trading.py`). The
[verification record](docs/research/paper_copy_trading/release/REPRODUCTION_STATUS.json)
documents the clean-room numerical reproduction run and the leader-price-floor
verification against the frozen inputs. Use the `frl-v1` download and SHA-256
above for this release.

- `analysis/clients/`, `analysis/collectors/`, `analysis/studies/d1_rebuild/`: Core protocol, scoring, validator, simulation, and sensitivity-grid modules (`d1_rebuild` and `wi204`-`wi213` are internal study module prefixes).
- `analysis/metrics_v2/`: Checked-in references for the floor sensitivity, clock audits, comparison pools, and policy grids. Use the [results index](RESULTS_INDEX.md) to locate an item.
- `docs/research/paper_copy_trading/`: Reference figures and figure-generation scripts (`submission/figures/`, with the article layout in `submission/figures/frl/`) plus the reproduction status record (`release/REPRODUCTION_STATUS.json`).
- `tools/`: Reproduction orchestrator (`reproduce_copy_trading.py`), numerical/clock/audit verifiers, and unit test suite.

## License

- Code: [MIT](LICENSE-code).
- Original derived datasets, annotations, schemas, manifests, and documentation: [CC-BY-4.0](LICENSE-data) (third-party source records in `polymarket-copy-trading-data.zip` are not relicensed and remain subject to their source terms).
