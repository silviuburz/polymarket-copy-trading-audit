# Project landing page

The [project page](https://silviuburz.github.io/polymarket-copy-trading-audit/)
compares the returns on the same copied trades under two pricing rules.
It links to the article and the replication package. It does not host the
manuscript or the data archives.

## Page conventions

Keep the publication details, ORCID links and affiliations above the opening
question. Use **Read the paper**, **Code & replication** and **Cite this work**
once each. Place the website link beside the first author's name. Label
the footer link **Research overview**. Keep this page's own canonical URL.

Place **Supplementary material** below the three actions. Show the page
count and link straight to the PDF. The price-limit answer links to
[Table S11 on page 10](./supplement.pdf#page=10) of the same file.

Describe what the study tested and what the software did. Keep author
names in the byline, citations and metadata rather than repeating them
in the methods and findings.

The affiliation numbers are 1 for Georgia Institute of Technology and 2 for
National University of Science and Technology POLITEHNICA Bucharest.
The first author lists both institutions. The other authors list only
POLITEHNICA Bucharest.

Keep the 1,470-trade comparison separate from the 132 books with enough
shares for a $100 purchase. Link the headline returns to their
[source fields](../RESULTS_INDEX.md#the-headline-result). Preserve `#entry-prices`,
`#order-book-check`, `#wallet-concentration`, `#oracle-timing` and
`#sensitivity-checks`. Start `#methods` with the delay and entry-price
questions. Follow the methods with the verbatim abstract, materials,
citation and licenses.

## Entry price comparison

Open `#demo` to compare the first 60 days. The delay test holds the same
1,152 trades fixed at target waits of 1, 5, 15, 30 and 60 minutes. The next
price in the archive can come later. The test does not measure live fills.

The `delay-results` block uses Table C.1. For each delay, take the mean
return per trade and the 95% interval grouped by leader from
`prospective.delays[].common_support_summary` in the
[archived price](../analysis/metrics_v2/wi212_latency_decay_audit_60d.json)
and [price floor](../analysis/metrics_v2/leader_price_floor_delay_60d_20261119.json)
results. For the one-minute versus one-hour difference in Table C.1,
use `paired_vs_one_hour.leader_bootstrap.ci95`. That interval applies to
the difference, not to either mean.

The first gap in the demo compares the rules at the selected delay. The second
subtracts the lowest mean from the highest across all five waits for the
selected rule. Both use unrounded returns per $100.

The other two samples use the same `data-claim` fields as the findings.
The leaders' own prices apply only to all 1,470 trades. Sellers' asking
prices apply only to the 132 usable books. Switching samples keeps a shared
price rule or returns to the archived price plus one cent. At 60 minutes,
the floor gives $99.22 for the delay test, compared with $99.42 for all
trades. The floor gives $93.38 on the 132 books.

The second question uses the [price-limit test](../analysis/metrics_v2/leader_price_floor_cases_20261119.json)
in Supplementary Table S11. Look for `G1_fill_le_leader` in `prospective150`
at 3,600 seconds, not the 60-day sample used by the demo.
The rule accepts an archived price plus one cent at or below the leader's
price. It does not establish that a buyer could trade at that price.
The order of events also cannot establish why a leader bought.

## Local preview

From the repository root, run:

```powershell
python -m http.server 8765 --bind 127.0.0.1 --directory docs
```

Open `http://127.0.0.1:8765/`. Stop the server with Ctrl+C. No build step or
package installation is required.

Check each panel with the keyboard and on a narrow screen. With JavaScript
off, readers can still scroll each figure, open it at full size, expand the
methods and download the citation. In print, show each whole figure without
the selection. After changing CSS or JavaScript, set its `?v=` in `index.html`
to the first seven characters of the file's SHA-256 checksum.

## Files and checks

- [index.html](./index.html) contains the article details and results.
- [styles.css](./styles.css) controls screen and print layouts.
- [site.js](./site.js) handles the price comparison, panel selection and BibTeX copying.
- [citation.bib](./citation.bib) matches the citation on the page.
- [supplement.pdf](./supplement.pdf) is an unchanged copy of the
  [12-page supplement](https://ars.els-cdn.com/content/image/1-s2.0-S1544612326017496-mmc1.pdf)
  published with the [article](https://doi.org/10.1016/j.frl.2026.111223).
- [Figure 2](./assets/order-books.png) shows order-book coverage and returns.
  [Figure 3](./assets/returns-and-concentration.png) shows how much the
  results depend on price ranges and individual wallets.

Run the site checks from the repository root:

```powershell
python tools/test_site.py
```

The tests compare the page with the stored results in `analysis/metrics_v2/`
and the citation files. They also check local links and script dependencies.
To include the price, delay and sample controls, use Python with Playwright
and set `$env:SITE_BROWSER = "msedge"` before running the command on a
machine with Edge.

## GitHub Pages setup

In repository **Settings → Pages**, set the source to **Deploy from a branch**,
branch **main**, folder **/docs**. The `.nojekyll` file serves the directory as
plain static files without affecting `docs/research/`.
