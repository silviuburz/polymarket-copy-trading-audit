# Realistic Entry Prices Turn Apparent Polymarket Copy-Trading Profits into Losses

[![Article DOI](https://img.shields.io/badge/Finance%20Research%20Letters-10.1016%2Fj.frl.2026.111223-eb6500)](https://doi.org/10.1016/j.frl.2026.111223)
[![Zenodo DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25319504.svg)](https://doi.org/10.5281/zenodo.25319504)
[![Project page](https://img.shields.io/badge/project%20page-silviuburz.github.io-2ea44f)](https://silviuburz.github.io/polymarket-copy-trading-audit/)
[![Code license: MIT](https://img.shields.io/badge/code-MIT-yellow)](LICENSE-code)
[![Derived data license: CC BY 4.0](https://img.shields.io/badge/derived%20data-CC%20BY%204.0-lightgrey)](LICENSE-data)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab?logo=python&logoColor=white)](requirements-lock.txt)

On the same 1,470 copied trades, the mean simulated return changed from
+20.53% to −0.58% when the follower had to pay at least the leader's price.
This repository lets you check both results and rerun the study offline.

Silviu Burz, Costin-Gabriel Chiru and Traian Rebedea. *Finance Research
Letters* 115 (2027), article 111223. See [CITATION.cff](./CITATION.cff)
for the article and archive identifiers. Zenodo preserves the code at
`frl-r1` and both data archives.

## Start here

To check a number without running code, use these two guides:

- [RESULTS_INDEX.md](RESULTS_INDEX.md) maps each result in the article and
  [online supplement](./docs/supplement.pdf) to a file and field. Start
  with the two headline returns.
- [DATA_DICTIONARY.md](DATA_DICTIONARY.md) describes the inputs, their
  units and how the authors collected them.

The full calculation uses two archives of about 1 GB each. After download,
neither part needs a network connection or an API key. The program checks
the inputs against the archive's file list. It stops if a result differs
from the reference copy.

- Part 1 takes about 75 minutes. It runs both pricing rules on the same trades,
  checks the returns and runs 1,030 variations of the strategy. It covers
  Tables 1-5, A.1-A.3, B.1 and C.1, Figures 1, 3 and 4, and the supplement.
- Part 2 takes about 12 minutes and needs both archives. It reconstructs the
  order books and checks other buyers' trades. It dates proposed outcomes
  from blockchain records and compares two versions of the Polymarket Data
  API. It also tests three alternative inputs and a ranking based on midrange
  prices. These checks cover Appendix E, Figure 2 and the midrange row of
  Table 4.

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
- The full run starts with those checks. It downloads both archives, verifies
  their SHA-256 checksums and extracts them. It deletes the ZIP files after
  extraction. Then it runs both parts and draws all four article figures.
- The script prints each step with its time and ends with `PASSED` or `FAILED`
  for each check. `replication/SUMMARY.md` keeps the result, and
  `replication/logs/` keeps the full log.
- If a step fails, follow the message and run the same command again.
  The script keeps completed parts.
- To use the Zenodo copies, put both ZIP files in `replication/data/` before
  the full run. The script checks their SHA-256 and skips the download.
- Options: `--part 1` or `--part 2` runs one part; `--work-dir PATH` puts the
  data and outputs on another disk; `--python PATH` chooses the Python
  interpreter. To remove everything that the script made, delete
  `replication/` and `.venv/`.

## Run the parts by hand

Install the pinned packages with `python -m pip install -r requirements-lock.txt`.
Download both archives from the table or the Zenodo record above. Check the
SHA-256 values with `sha256sum` on Linux or `Get-FileHash -Algorithm SHA256`
in PowerShell. Extract the files outside the checkout.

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

## What each run checks

### Part 1

The simulator prices a copy at the archived price `m` plus the premium `c`.
The floor raises that price to `max(m + c, p_leader)`, where `p_leader` is
the price the leader paid. The simulator recomputes returns by price range,
holding time and premium. It also checks intervals, equal weights per leader,
comparisons with random wallets and how long leaders keep their ranks.

The remaining checks cover how often resampled groups include each leader,
the synthetic break-even grid, 24 validation cases and 1,030 policy variations.
Part 1 also checks sources, receipts and timing, and draws five figures.

Inputs include the saved trades, positions, prices, settlements and Polygon
node responses. Polymarket closed Data API v1 in November 2026. The program
uses the dates and settings in `policy_freeze_20260522.json`, the join counts
for scoring fields and the totals for each API endpoint as supplied.

### Part 2

Part 2 recomputes the Appendix E numbers, the midrange row of Table 4 and
the related text values. It calls the Part 1 simulator for the three extra
runs and the midrange rule.

The archives list checksums for the original PMXT hourly order books,
wallet files from both API versions and daily snapshots. They do not include
those original collections. The checks start from the stored events and
their normalized timestamps. They use the recorded price lookups, node
responses and the counts and digests of trade keys for each wallet.
Both API versions returned the same keys for every wallet.

The check on reconstruction accuracy uses the supplied list of assets with
paired snapshots. One calibration reading comes from the archive. The end
of the results index identifies it.

## Repository layout

- `reproduce_all.py` runs the steps under Start here. The runner itself
  needs only the Python standard library.
- `tools/` contains the runners and tests. Part 1 uses
  `reproduce_copy_trading.py` and `copy_trading_repro_*.py`. Part 2 uses
  `reproduce_frl_r1.py` and `frl_r1_replay.py`.
- The authors built the second archive on the collection machine using
  `export_frl_r1_facts.py` and `prepare_frl_r1_inputs.py` in `tools/`.
  You do not need these scripts to rerun the study.
- `tools/frl_r1_results_index.py` and `tools/frl_r1_data_dictionary.py`
  write the Part 2 entries in the results index and data dictionary.
- `analysis/`: the code that collected the data and computed the results; the
  Part 2 scripts are `studies/d1_rebuild/frl_r1_*.py` (`d1_rebuild` and
  `wi204`-`wi213` are internal module names).
- `analysis/metrics_v2/`: the reference outputs, with which the runs compare
  their results; no run reads them as inputs. The Part 2 outputs are in
  `frl_r1_book_check_20261202/`.
- `docs/research/paper_copy_trading/`: reference figures and their scripts
  under `submission/figures/`. The file `release/REPRODUCTION_STATUS.json`
  records both commands on a fresh clone. It lists the environment, check
  results and SHA-256 checksums of inputs, programs, outputs and figures.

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

- Code: MIT.
- Derived data, schemas, manifests and documentation: CC BY 4.0.
  Third-party source records in the two data archives keep their source terms;
  the PMXT order-book rows in `polymarket-copy-trading-r1-data.zip` are CC BY
  4.0, credited to PMXT, from the unmodified Pendulum Flow mirror.
