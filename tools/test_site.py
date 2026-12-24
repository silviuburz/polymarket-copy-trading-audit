"""Check the paper landing page's links, citation, figures, and numerical claims."""
import hashlib
import json
import os
import struct
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "docs"
METRICS = ROOT / "analysis" / "metrics_v2"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"}


class PaperPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = set()
        self.links = []
        self.stack = []
        self.values = {}
        self.meta = {}
        self.author_affiliations = {}
        self.images = []
        self.figure_scrollers = []
        self.scripts = []
        self.visible = []

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        identifier = attributes.get("id")
        if identifier:
            if identifier in self.ids:
                raise ValueError(f"Duplicate page ID: {identifier}")
            self.ids.add(identifier)
        for key in ("href", "src"):
            if key in attributes:
                self.links.append(attributes[key])
        if tag == "meta":
            key = attributes.get("name") or attributes.get("property")
            if key:
                self.meta.setdefault(key, []).append(attributes["content"])
        if tag == "a" and attributes.get("href", "").startswith("https://orcid.org/"):
            self.author_affiliations[attributes["href"]] = attributes.get("aria-describedby", "").split()
        if tag == "div" and attributes.get("class") == "figure-scroll":
            self.figure_scrollers.append(attributes)
        if tag == "img":
            self.images.append(attributes)
        if tag == "script":
            self.scripts.append(attributes)
        if tag not in VOID:
            field = attributes.get("data-claim") or identifier
            self.stack.append((tag, field))
            if field:
                self.values[field] = ""

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack or self.stack[-1][0] != tag:
            raise ValueError(f"Unexpected closing tag: {tag}")
        self.stack.pop()

    def handle_data(self, data):
        for _tag, field in self.stack:
            if field:
                self.values[field] += data
        if not any(tag in ("script", "style", "head") for tag, _field in self.stack):
            self.visible.append(data)


def read_page():
    page = PaperPage()
    page.feed((SITE / "index.html").read_text(encoding="utf-8"))
    page.close()
    if page.stack:
        raise ValueError("Unclosed HTML elements")
    return page


def signed_pct(value: float) -> str:
    return f"{value:+.2f}%".replace("-", "\u2212")


def signed_num(value: float) -> str:
    return f"{value:+.2f}".replace("-", "\u2212")


class PaperSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = read_page()

    def test_title_and_authors_match_metadata(self):
        title = "Realistic Entry Prices Turn Apparent Polymarket Copy-Trading Profits into Losses"
        self.assertEqual(self.page.values["paper-title"], title)
        self.assertEqual(self.page.meta["citation_title"], [title])
        self.assertEqual(
            self.page.meta["citation_author"],
            ["Burz, Silviu", "Chiru, Costin-Gabriel", "Rebedea, Traian"],
        )
        self.assertEqual(self.page.meta["citation_journal_title"], ["Finance Research Letters"])
        self.assertIn("https://silviuburz.com/", self.page.links)
        self.assertIn("https://silviuburz.com/research/", self.page.links)

    def test_authors_reference_their_affiliations(self):
        self.assertEqual(self.page.author_affiliations, {
            "https://orcid.org/0009-0007-3074-8414": ["affiliation-1", "affiliation-2"],
            "https://orcid.org/0000-0002-1142-8008": ["affiliation-2"],
            "https://orcid.org/0000-0002-7255-5537": ["affiliation-2"],
        })
        self.assertEqual(self.page.values["affiliation-1"], "Georgia Institute of Technology")
        self.assertEqual(
            self.page.values["affiliation-2"],
            "National University of Science and Technology POLITEHNICA Bucharest",
        )

    def test_visible_results_match_reference_artifacts(self):
        primary = json.loads((METRICS / "leader_price_floor_primary_20261119.json").read_text(encoding="utf-8"))
        cases = json.loads((METRICS / "leader_price_floor_cases_20261119.json").read_text(encoding="utf-8"))
        reviewer = json.loads((METRICS / "reviewer_revision_audit_20260726.json").read_text(encoding="utf-8"))
        r1_dir = METRICS / "frl_r1_book_check_20261202"
        book = json.loads((r1_dir / "frl_r1_book_check_summary.json").read_text(encoding="utf-8"))["R1@t_p"]
        timing = json.loads((r1_dir / "frl_r1_entry_timing_summary.json").read_text(encoding="utf-8"))
        midrange = json.loads((r1_dir / "frl_r1_midrange_summary.json").read_text(encoding="utf-8"))
        probe = json.loads((r1_dir / "frl_r1_midpoint_probe.json").read_text(encoding="utf-8"))["summary"]["all"]

        p60 = primary["arms"]["prospective_days_1_60"]
        limited = next(case for case in cases["cases"]
                       if case["arm"] == "prospective150" and case["execution"]["delay"] == 3600
                       and case["execution"]["gate"] == "G1_fill_le_leader")
        limited_floor = limited["floors"]["leader_fill_floor"]["summary"]
        self.assertEqual(limited["baseline"]["n"], limited_floor["n"])
        self.assertLess(limited_floor["ci95"][0], 0)
        self.assertGreater(limited_floor["ci95"][1], 0)
        remaining = p60["baseline"]["drop_top_two"]
        remaining_floor = p60["floors"]["leader_fill_floor"]["summary"]["drop_top_two"]
        self.assertEqual(remaining["n"], remaining_floor["n"])
        for result in (remaining, remaining_floor):
            self.assertLessEqual(result["ci95"][0], 0)
            self.assertGreaterEqual(result["ci95"][1], 0)
        hist = primary["arms"]["historical"]
        usable = book["usable_all"]
        mid150 = midrange["arms"]["prospective150"]["midrange_brier"]

        expected = {
            "d60-archived": signed_pct(p60["baseline"]["mean_pct"]),
            "d60-archived-low": signed_num(p60["baseline"]["ci95"][0]),
            "d60-archived-high": signed_num(p60["baseline"]["ci95"][1]),
            "d60-leader-own": signed_pct(p60["leader_own_return_same_events"]["mean_pct"]),
            "d60-n": f"{p60['baseline']['n']:,}",
            "d60-floor": signed_pct(p60["floors"]["leader_fill_floor"]["summary"]["mean_pct"]),
            "d60-floor-low": signed_num(p60["floors"]["leader_fill_floor"]["summary"]["ci95"][0]),
            "d60-floor-high": signed_num(p60["floors"]["leader_fill_floor"]["summary"]["ci95"][1]),
            "price-limit-n": f"{limited['baseline']['n']:,}",
            "price-limit-archived": signed_pct(limited["baseline"]["mean_pct"]),
            "price-limit-floor": signed_pct(limited_floor["mean_pct"]),
            "remaining-n": str(remaining["n"]),
            "remaining-archived": signed_pct(remaining["mean_pct"]),
            "remaining-floor": signed_pct(remaining_floor["mean_pct"]),
            "r1-usable": f"{usable['n']:,}",
            "r1-book": signed_pct(usable["returns_book"]["mean_pct"]),
            "r1-floor": signed_pct(usable["returns_floor"]["mean_pct"]),
            "r1-archived": signed_pct(usable["returns_stub"]["mean_pct"]),
            "r1-full-share": f"{100 * usable['share_full_100_le_stub']:.1f}%",
            "top2-share": f"{100 * reviewer['prospective_concentration']['top_2_share']:.2f}%",
            "proposals-before-tp": f"{timing['public_status']['all']['all']['proposal_before_entry']:,}",
            "proposals-before-buy": f"{timing['exploratory_proposal_phase']['before_leader_buy']['n']:,}",
            "grid-positive-ci": str(sum(arm["leader_fill_floor"]["ci95_above_zero"] for arm in cases["overview"].values())),
            "grid-total": f"{sum(arm['entries'] for arm in cases['overview'].values()):,}",
            "midrange-150-archived": signed_pct(mid150["stub_mean_pct"]),
            "midrange-150-floor": signed_pct(mid150["floor_mean_pct"]),
            "hist-n": f"{hist['baseline']['n']:,}",
            "hist-floor": signed_pct(hist["floors"]["leader_fill_floor"]["summary"]["mean_pct"]),
            "hist-archived": signed_pct(hist["baseline"]["mean_pct"]),
            "r1-no-ask": f"{book['status']['all']['empty_ask_side']:,}",
            "probe-no-ask-matches": f"{probe['no_ask_m_matches_bid_to_one_mid']:,}",
            "probe-no-ask-total": f"{probe['cases']['no_ask']:,}",
        }
        for field, value in expected.items():
            with self.subTest(field=field):
                self.assertEqual(self.page.values[field].strip(), value)

    def test_delay_results_use_the_same_trades_for_both_rules(self):
        displayed = json.loads(self.page.values["delay-results"])
        for rule, filename in (("archived", "wi212_latency_decay_audit_60d.json"),
                               ("floor", "leader_price_floor_delay_60d_20261119.json")):
            source = json.loads((METRICS / filename).read_text(encoding="utf-8"))["prospective"]
            count = source["common_support"]["n"]
            self.assertIn(f"{count:,}", self.page.values["waits"])
            self.assertEqual(list(displayed), [str(r["delay_seconds"] // 60) for r in source["delays"]])
            for row in source["delays"]:
                summary = row["common_support_summary"]
                minutes = row["delay_seconds"] // 60
                self.assertEqual(summary["n"], count)
                self.assertEqual(displayed[str(minutes)][rule],
                                 [summary["event_weighted_mean_pct"], *summary["leader_clustered"]["ci95"]])
                if minutes == 1:
                    excluded = row["coverage"]["excluded"]["infeasible_fill"]
                    self.assertEqual(self.page.values["delay-excluded"], str(excluded))
                    self.assertEqual(count + excluded, row["coverage"]["requested"])
                    low, high = row["paired_vs_one_hour"]["leader_bootstrap"]["ci95"]
                    self.assertLess(low, 0)
                    self.assertGreater(high, 0)
                if minutes in (1, 60):
                    self.assertEqual(self.page.values[f"delay-{minutes}-{rule}"],
                                     signed_pct(summary["event_weighted_mean_pct"]))

    @unittest.skipUnless(os.environ.get("SITE_BROWSER"), "Set SITE_BROWSER for the Playwright checks")
    def test_delay_selection_and_sample_switches(self):
        from playwright.sync_api import sync_playwright

        rows = json.loads(self.page.values["delay-results"])
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ["SITE_BROWSER"])
            page = browser.new_page(reduced_motion="reduce")
            page.set_default_timeout(4000)
            page.goto((SITE / "index.html").as_uri() + "#demo")
            demo = page.locator("#demo")
            value = demo.locator("#settlement-value")
            for minutes, row in rows.items():
                demo.locator(f'[name=delay][value="{minutes}"]').check()
                for rule in ("archived", "floor"):
                    demo.locator(f"[data-timing={rule}]").check()
                    self.assertEqual(value.inner_text(), f"${100 + row[rule][0]:.2f}")
                    gap = row["archived"][0] - row["floor"][0]
                    self.assertEqual(demo.locator("#price-gap").inner_text(), f"${gap:.2f}")
                    means = [r[rule][0] for r in rows.values()]
                    self.assertEqual(demo.locator("#delay-gap").inner_text(), f"${max(means) - min(means):.2f}")

            demo.locator("[value=all]").check()
            self.assertTrue(demo.locator("#waits").is_hidden())
            self.assertEqual(value.inner_text(), "$99.42")
            demo.locator("[data-all=d60-leader-own]").check()
            demo.locator("[value=books]").check()
            self.assertEqual(value.inner_text(), "$107.09")
            demo.locator("[data-books=r1-book]").check()
            self.assertEqual(value.inner_text(), "$92.82")
            demo.locator("[value=timing]").check()
            self.assertEqual(value.inner_text(), "$121.95")
            self.assertTrue(demo.locator("[data-books=r1-book]").is_disabled())
            browser.close()

    def test_local_links_and_page_anchors_resolve(self):
        for link in self.page.links:
            parsed = urlsplit(link)
            if parsed.scheme:
                self.assertEqual(parsed.scheme, "https", link)
                continue
            self.assertFalse(parsed.netloc, link)
            self.assertFalse(parsed.path.startswith("/"), link)
            if parsed.path:
                path = (SITE / unquote(parsed.path)).resolve()
                self.assertTrue(path.is_relative_to(SITE), link)
                self.assertTrue(path.is_file(), link)
            else:
                self.assertIn(parsed.fragment, self.page.ids, link)

    def test_supplement_and_table_s11_link_to_the_same_local_pdf(self):
        self.assertIn("supplement.pdf", self.page.links)
        self.assertIn("supplement.pdf#page=10", self.page.links)
        pdf = (SITE / "supplement.pdf").read_bytes()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))

    def test_bibtex_download_and_display_are_identical(self):
        citation = (SITE / "citation.bib").read_text(encoding="utf-8").strip()
        self.assertEqual(self.page.values["bibtex"].strip(), citation)
        self.assertIn("{Burz, Silviu and Chiru, Costin-Gabriel and Rebedea, Traian}", citation)
        self.assertIn("{Finance Research Letters}", citation)

    def test_citation_details_agree_across_page_bibtex_and_citation_file(self):
        article, archive = "10.1016/j.frl.2026.111223", "10.5281/zenodo.25319504"
        self.assertEqual(self.page.meta["citation_doi"], [article])
        self.assertEqual(self.page.meta["citation_volume"], ["115"])
        self.assertEqual(self.page.meta["citation_publication_date"], ["2027"])
        self.assertIn(f"https://doi.org/{article}", self.page.links)
        self.assertIn(f"https://doi.org/{archive}", self.page.links)
        bib = (SITE / "citation.bib").read_text(encoding="utf-8")
        for field in (f"doi     = {{{article}}}", "volume  = {115}", "year    = {2027}", "pages   = {111223}"):
            self.assertIn(field, bib)
        cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertIn(f'\ndoi: "{archive}"', cff)
        for field in (f'\n  doi: "{article}"', "\n  volume: 115\n", "\n  year: 2027\n", '\n  start: "111223"\n'):
            self.assertIn(field, cff)
        self.assertNotIn("in-press", cff)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"https://doi.org/{article}", readme)
        self.assertIn(f"https://doi.org/{archive}", readme)

    def test_figure_scrollers_have_keyboard_access_and_instructions(self):
        self.assertEqual(len(self.page.figure_scrollers), len(self.page.images))
        for scroller, image in zip(self.page.figure_scrollers, self.page.images):
            self.assertEqual(scroller["tabindex"], "0")
            self.assertEqual(scroller["role"], "region")
            self.assertIn(scroller["aria-label"], image["alt"])
            self.assertIn("scroll horizontally", self.page.values[scroller["aria-describedby"]])

    def test_figures_and_social_preview_dimensions_match_files(self):
        self.assertEqual(len(self.page.images), 2)
        for image in self.page.images:
            self.assertGreater(len(image["alt"]), 80)
            path = SITE / image["src"]
            raw = path.read_bytes()
            self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
            w, h = struct.unpack(">II", raw[16:24])
            self.assertEqual((int(image["width"]), int(image["height"])), (w, h))

        base = "https://silviuburz.github.io/polymarket-copy-trading-audit/"
        self.assertEqual(self.page.meta["og:url"], [base])
        self.assertEqual(self.page.meta["og:type"], ["article"])
        self.assertEqual(self.page.meta["twitter:card"], ["summary_large_image"])
        preview_url = self.page.meta["og:image"][0]
        self.assertTrue(preview_url.startswith(base))
        preview = (SITE / preview_url.removeprefix(base)).read_bytes()
        self.assertEqual(
            struct.unpack(">II", preview[16:24]),
            (int(self.page.meta["og:image:width"][0]), int(self.page.meta["og:image:height"][0])),
        )

    def test_site_has_no_external_runtime_dependencies(self):
        version = hashlib.sha256((SITE / "site.js").read_bytes()).hexdigest()[:7]
        self.assertEqual(self.page.scripts, [
            {"src": f"site.js?v={version}", "defer": None},
            {"id": "delay-results", "type": "application/json"},
        ])
        css = (SITE / "styles.css").read_text(encoding="utf-8")
        self.assertNotIn("@import", css)
        self.assertNotIn("url(", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertTrue((SITE / ".nojekyll").is_file())
        self.assertIn('href="#main"', (SITE / "index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
