# Realistic Entry Prices Turn Apparent Polymarket Copy-Trading Profits into Losses

[![Article DOI](https://img.shields.io/badge/Finance%20Research%20Letters-10.1016%2Fj.frl.2026.111223-eb6500)](https://doi.org/10.1016/j.frl.2026.111223)
[![Zenodo DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25319504.svg)](https://doi.org/10.5281/zenodo.25319504)
[![Project page](https://img.shields.io/badge/project%20page-silviuburz.github.io-2ea44f)](https://silviuburz.github.io/polymarket-copy-trading-audit/)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-yellow)](LICENSE-code)
[![Derived data license: CC BY 4.0](https://img.shields.io/badge/derived%20data-CC%20BY%204.0-lightgrey)](LICENSE-data)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab?logo=python&logoColor=white)](requirements-lock.txt)

Code, data, and reference outputs for the Finance Research Letters article by
Silviu Burz, Costin-Gabriel Chiru, and Traian Rebedea. With this package you
can find the source of every number in the article and recompute all of them
offline from frozen data.

**Project website:** [silviuburz.github.io/polymarket-copy-trading-audit](https://silviuburz.github.io/polymarket-copy-trading-audit/)

**Article:** *Finance Research Letters* 115 (2027), article 111223,
[doi:10.1016/j.frl.2026.111223](https://doi.org/10.1016/j.frl.2026.111223).

**Archived copy:** the code at tag `frl-r1` and both data archives are on
Zenodo, [doi:10.5281/zenodo.25319504](https://doi.org/10.5281/zenodo.25319504).

Citation details are in [CITATION.cff](./CITATION.cff).

## Start here

**Check a number without running anything.** Two guides describe the package:

- [RESULTS_INDEX.md](RESULTS_INDEX.md) shows where each table, figure, and
  number of the article and its online supplement comes from: the output file
  in this repository and the field inside it.
- [DATA_DICTIONARY.md](DATA_DICTIONARY.md) describes each input file: what it
  holds, the units of its fields, and where, when, and how its data were
  collected.

**Recompute everything.** The analysis has two parts. Each part has a data
archive of about 1 GB, attached to a GitHub release, and an offline run. An
offline run needs no internet connection and no API key: it checks every
input file against the archive's manifest, recomputes every output from the
frozen inputs, and stops at the first value that differs from the reference
copy in this repository.

- **Part 1: core backtest and sensitivity grid.** It covers Tables 1-5, A.1-A.3,
  B.1, and C.1, Figures 1, 3, and 4, and the online supplement. Its data archive is
  `polymarket-copy-trading-data.zip` (release `frl-v1`). The offline run takes
  about 75 minutes. It simulates every copied trade again under both price
  rules: the archived price plus a premium, and the leader-price floor. Then it
  recomputes the returns, intervals, comparison pools, persistence tests, and
  audits, runs the 1,030 cases of the sensitivity grid, and draws the figures.
- **Part 2: order-book, oracle-timing, midrange, and API checks.** It covers
  Appendix E (Tables E.1-E.5), Figure 2 (which plots the values of Tables E.1
  and E.2), the midrange row of Table 4, and the related
  text. Its data archive is `polymarket-copy-trading-r1-data.zip` (release
  `frl-r1`); it also reads the Part 1 archive. The offline run takes about 12
  minutes. It rebuilds the order book at the price time of each copied trade
  from archived order-book rows, and it finds other buyers' purchases. It dates
  the oracle's outcome proposals from on-chain events and compares the v1 and
  v2 Polymarket Data APIs. It also reruns the baseline policy on three other
  input sets and applies the midrange ranking rule.

Neither run collects data from the internet again; the data dictionary says
where every input came from.

### Run everything

You need Python 3.12, an internet connection for the downloads, about 22 GiB
of free disk space, and 8 GB of memory. The package was tested on Ubuntu
24.04 (x86_64, 2 virtual CPUs, 8 GB of memory) with Python 3.12.3. On Windows,
use Ubuntu in the Windows Subsystem for Linux (WSL), version 2.

```bash
git clone --branch frl-r1 https://github.com/silviuburz/polymarket-copy-trading-audit.git
cd polymarket-copy-trading-audit
python3 reproduce_all.py --quick   # about 2 minutes, no data download
python3 reproduce_all.py           # about 1.5 hours: downloads the data (about 2 GB) and reruns everything
```

- `--quick` installs the pinned packages of `requirements-lock.txt` into
  `.venv`, runs the unit tests, checks every Part 2 number of the results
  index against the stored outputs, and recomputes the Part 1 headline
  returns from the stored ledgers.
- The full run does the same, then downloads both data archives, checks their
  SHA-256, extracts them (and deletes the ZIP files), runs Parts 1 and 2, and
  draws the article's figures: Figures 1, 3, and 4 from the Part 1 outputs, and
  Figure 2 from the Part 2 outputs.
- The script prints each step with its time and ends with `PASSED` or `FAILED`
  for each check. `replication/SUMMARY.md` keeps the result, and
  `replication/logs/` keeps the full log.
- If a step stops, for example for lack of disk space, the script says why and
  what to do. Run the same command again to continue: finished parts are kept.
- To use the copies of the data archives on Zenodo instead of the GitHub
  downloads, put both ZIP files in `replication/data/` before the full run.
  The script checks their SHA-256 and does not download them again.
- Options: `--part 1` or `--part 2` runs one part; `--work-dir PATH` puts the
  data and outputs on another disk; `--python PATH` chooses the Python
  interpreter. To remove everything that the script made, delete
  `replication/` and `.venv/`.

The rest of this file is reference material: how to run each part by hand,
what each run recomputes, and where the code is.

## Run the parts by hand

Install the pinned packages with `python -m pip install -r requirements-lock.txt`.
Download the two archives (from the links below, or from the
[Zenodo record](https://doi.org/10.5281/zenodo.25319504), which holds the same
files), compare their SHA-256 with the values below
(`sha256sum` on Linux, `Get-FileHash -Algorithm SHA256` in PowerShell), and
extract them outside the checkout:

| archive | release | bytes | SHA-256 |
|---|---|---:|---|
| [polymarket-copy-trading-data.zip](https://github.com/silviuburz/polymarket-copy-trading-audit/releases/download/frl-v1/polymarket-copy-trading-data.zip) | `frl-v1` | 1,039,964,039 | `bfe5a9c1fd292e4874ff3e4c66f7e8e91cca52e9395c5863f6054e9fd1222356` |
| [polymarket-copy-trading-r1-data.zip](https://github.com/silviuburz/polymarket-copy-trading-audit/releases/download/frl-r1/polymarket-copy-trading-r1-data.zip) | `frl-r1` | 1,037,561,640 | `037859f68346236a519a8303e28c42ed6ca984ddaf3d6e42c9dca1799418ccf9` |

Then run these commands from the checkout. `DATA_DIR` is the extracted
`polymarket-copy-trading-data` folder, and `R1_DATA_DIR` is the extracted
`polymarket-copy-trading-r1-data` folder.

```bash
# Part 1, then the article's Figures 1, 3, and 4 from its outputs
python tools/reproduce_copy_trading.py --data-root "DATA_DIR" --out reproduced
python docs/research/paper_copy_trading/submission/figures/scripts/make_frl_figures.py --only 1 3 4 --metrics-dir reproduced/analysis/metrics_v2 --out-dir reproduced/figures/frl
# Part 2, then the article's Figure 2 from its outputs
python tools/reproduce_frl_r1.py --data-root "R1_DATA_DIR" --v1-data-root "DATA_DIR" --out reproduced_r1
python docs/research/paper_copy_trading/submission/figures/scripts/make_frl_figures.py --only 2 --metrics-dir reproduced_r1/analysis/metrics_v2 --out-dir reproduced_r1/figures/frl
```

- **Output.** Each `--out` folder must be new and outside the data folders.
  A run writes `reproduction.log` (progress, with UTC times),
  `analysis/metrics_v2/` (the recomputed outputs), `verification/` (one
  comparison report per component or step), and `reproduction_report.json`,
  which says `"complete_reproduction": true` when every output matched. Part 1
  also writes its five figures to `figures/`; the results index names them.
- **Disk.** Keep at least 20 GiB free. Both runs stop when less than 15 GiB is
  free.
- **What a match means.** Part 1 compares every number that a recomputed
  output and its reference both hold: integers exactly, and other numbers
  within 1e-8 (1e-6 for values stored with six decimals). Part 2 also requires
  every value of the reference to be present, with text, true/false values,
  and list lengths equal; `tools/frl_r1_reproduction_contract.json` lists the
  few fields that it does not compare (`ignored`, such as run times), each with
  its reason.
- **Without the data.** Two quick checks need no archive, but they do not
  replace the full runs:
  - `python tools/frl_r1_results_index.py --check` checks every Part 2 number
    of the results index against the reference outputs;
  - `python tools/verify_copy_trading_results.py --out validation/primary_ledger.json`
    recomputes the Part 1 headline returns from the stored ledgers.

Part 2 can also run one check: give `--steps` and a step name, and the runner
adds the steps that it needs. For example, `--steps book_summary` gives Tables
E.1 and E.2.

| step | article items | time |
|---|---|---|
| `ledger_numbers` | Sections 2.1 (Table 1 note) and 3 (floor-change share and elapsed delay) | under 1 s |
| `book_records` | Per-trade order-book records behind Tables E.1 and E.2 | 2 min |
| `book_summary` | Section 3; Tables E.1 and E.2 | 2 s |
| `midpoint` | Appendix E: what the archived price measures | 19 s |
| `other_buyers` | Section 3; Table E.3 | 18 s |
| `entry_timing` | Section 3; Table E.4 | 8 s |
| `captures` | Section 2.1; Table E.5, snapshot rows | 38 s |
| `v1v2` | Section 2.2; Table E.5, Data API rows | 52 s |
| `reruns` | Sections 2.1 and 2.2; Table E.5, rebuild and v2 rows | 2 min |
| `midrange` | Table 4, midrange row; Section 4.2 | 3 min |
| `validation` | Appendix E: rebuild accuracy | 2 min |
| `receipts` | Table E.3 note (feed legs match their on-chain receipts) | 2 s |
| `world_cup` | Table E.1 note (cross-check with the World Cup collector) | under 1 s |

## What the runs recompute and what they take as given

**Part 1**

- Recomputes every copied trade and its return under the archived-price rule,
  m + c, and the leader-price floor, max(m + c, p_leader). From these it
  recomputes the summaries by price range, holding time, and premium; the
  intervals and equal-leader means; the inclusion shares of a leader bootstrap
  (that is, a resampling of whole leaders with replacement); the comparisons
  with random wallets; and rank persistence. It also recomputes the synthetic
  breakeven grid, the 24 validator cases, the source, receipt, and clock
  audits, the 1,030 policy cases of the sensitivity grid, and the five figures.
- Takes as given the frozen normalized trades, positions, price histories,
  settlements, and cached replies of Polygon nodes (the live Polymarket Data
  API v1 closed in November 2026). It also takes as given the declared
  protocol dates and parameters (`policy_freeze_20260522.json`), the join
  counts of the raw scoring fields, and the accounting totals of the API
  endpoints.

**Part 2**

- Recomputes every number of Appendix E, the midrange row of Table 4, and the
  related text (the step table above lists the checks). For the three reruns
  and the midrange rule, the Part 1 simulator runs the baseline selection and
  trading policy again on the stored inputs.
- Takes as given the raw collections that are not redistributed: the hour
  files of PMXT (a public archive of Polymarket order-book messages), the Data
  API v1 and v2 wallet files, and the daily snapshot archives. The data archive
  lists the SHA-256 of each. It also takes as given the event stores and the
  strict-clock normalization that the reruns start from, the recorded price
  lookups and node replies, and the per-wallet counts and digests of the v1
  and v2 trade keys (the key lists are equal for every wallet). In the
  rebuild-accuracy hours, it takes as given the list of assets with a snapshot
  pair. One calibration reading is stored, not recomputed (see the end of the
  results index).

## Repository layout

- `reproduce_all.py`: the one-command run of Start here (Python standard
  library only).
- `tools/`: the runners (Part 1: `reproduce_copy_trading.py` and the
  `copy_trading_repro_*.py` modules; Part 2: `reproduce_frl_r1.py` and
  `frl_r1_replay.py`), the checks, and the unit tests. `export_frl_r1_facts.py`
  and `prepare_frl_r1_inputs.py` built the Part 2 archive on the authors'
  collection machine and are included for transparency.
  `frl_r1_results_index.py` and `frl_r1_data_dictionary.py` write Part 2 of the
  results index and Archive 2 of the data dictionary.
- `analysis/`: the code that collected the data and computed the results; the
  Part 2 scripts are `studies/d1_rebuild/frl_r1_*.py` (`d1_rebuild` and
  `wi204`-`wi213` are internal module names).
- `analysis/metrics_v2/`: the reference outputs, with which the runs compare
  their results; no run reads them as inputs. The Part 2 outputs are in
  `frl_r1_book_check_20261202/`.
- `docs/research/paper_copy_trading/`: the reference figures and their scripts
  (`submission/figures/`) and `release/REPRODUCTION_STATUS.json`, the record of
  a clean-room run of the two commands of Start here on a fresh clone (the
  environment, the result of each check, and the SHA-256 of every input,
  program, output, and figure).

## Software tests

```bash
python -m pytest -q -p no:cacheprovider
```

The tests use small synthetic files and run offline in a few seconds.

## Releases

The two data archives are attached to releases: Part 1
(`polymarket-copy-trading-data.zip`) to `frl-v1`, and Part 2
(`polymarket-copy-trading-r1-data.zip`) to `frl-r1`. `reproduce_all.py`
downloads both.

## License

- Code: [MIT](LICENSE-code).
- Derived data, schemas, manifests, and documentation: [CC BY 4.0](LICENSE-data).
  Third-party source records in the two data archives keep their source terms;
  the PMXT order-book rows in `polymarket-copy-trading-r1-data.zip` are CC BY
  4.0, credited to PMXT, from the unmodified Pendulum Flow mirror.
