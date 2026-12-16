# Project landing page

This directory holds the static GitHub Pages site for **Polymarket Copy-Trading
Audit**, accompanying the *Finance Research Letters* article *Realistic Entry
Prices Turn Apparent Polymarket Copy-Trading Profits into Losses* by Silviu
Burz, Costin-Gabriel Chiru, and Traian Rebedea. It summarizes the findings and
links to the replication materials in this repository. It contains no
manuscript PDF, no raw-data download, and no backend.

The author line retains all three ORCID profiles and includes a link to
[Silviu Burz's personal website](https://silviuburz.com/), and the footer links
to [Silviu Burz's research overview](https://silviuburz.com/research/). The
project's canonical address remains on GitHub Pages.

The affiliation numbers are 1 for Georgia Institute of Technology and 2 for
National University of Science and Technology POLITEHNICA Bucharest. Burz
lists both; Chiru and Rebedea list only 2. Match the journal proof if its
affiliation order differs.

**Website:** [silviuburz.github.io/polymarket-copy-trading-audit](https://silviuburz.github.io/polymarket-copy-trading-audit/)

## Local preview

From the repository root, run:

```powershell
python -m http.server 8765 --bind 127.0.0.1 --directory docs
```

Open `http://127.0.0.1:8765/`. Stop the server with Ctrl+C. No build step or
package installation is required.

The page and all links work without JavaScript; `site.js` only adds the
**Copy BibTeX** button and status text.

## Files and checks

- [index.html](./index.html) — title, authors, figures, main findings,
  abstract, replication links, and citation.
- [styles.css](./styles.css) — desktop, mobile, and print styling.
- [site.js](./site.js) — clipboard copy action only (no tracking or external
  scripts).
- [citation.bib](./citation.bib) — downloadable BibTeX entry.
- [assets/icon.svg](./assets/icon.svg) — favicon.
- [assets/order-books.png](./assets/order-books.png) and
  [assets/returns-and-concentration.png](./assets/returns-and-concentration.png)
  — Figures 2 and 3 from the article.

Run the site checks from the repository root:

```powershell
python tools/test_site.py
```

The checks bind visible result values to the checked-in reference JSONs under
`analysis/metrics_v2/`, verify BibTeX consistency, resolve local links and
anchors, and confirm zero external runtime dependencies.

## GitHub Pages setup

In repository **Settings → Pages**, set the source to **Deploy from a branch**,
branch **main**, folder **/docs**. The `.nojekyll` file serves the directory as
plain static files without affecting `docs/research/`.
