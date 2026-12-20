# Project landing page

The [project page](https://silviuburz.github.io/polymarket-copy-trading-audit/)
compares the returns on the same copied trades under two pricing rules.
It links to the article and the replication package. It does not host the
manuscript or the data archives.

## Page conventions

Keep the publication details, ORCID links and affiliations above the opening
question. Use **Read the paper**, **Code & replication** and **Cite this work**
once each. Link Silviu's website beside his name and the research overview in
the footer. Keep this page's own canonical URL.

The affiliation numbers are 1 for Georgia Institute of Technology and 2 for
National University of Science and Technology POLITEHNICA Bucharest. Burz
lists both. Chiru and Rebedea list only 2.

Keep the 1,470-trade comparison separate from the 132 books with enough
shares for a $100 purchase. Link the headline returns to their
[source fields](../RESULTS_INDEX.md#the-headline-result). Preserve `#entry-prices`,
`#order-book-check`, `#wallet-concentration`, `#oracle-timing` and
`#sensitivity-checks`. Put method questions below the findings. Follow them
with the verbatim abstract, materials, citation and licenses.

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
- [site.js](./site.js) handles panel selection and BibTeX copying.
- [citation.bib](./citation.bib) matches the citation on the page.
- [Figure 2](./assets/order-books.png) shows order-book coverage and returns.
  [Figure 3](./assets/returns-and-concentration.png) shows how much the
  results depend on price ranges and individual wallets.

Run the site checks from the repository root:

```powershell
python tools/test_site.py
```

The tests compare the page with the stored results in `analysis/metrics_v2/`
and the citation files. They also check local links and script dependencies.

## GitHub Pages setup

In repository **Settings → Pages**, set the source to **Deploy from a branch**,
branch **main**, folder **/docs**. The `.nojekyll` file serves the directory as
plain static files without affecting `docs/research/`.
