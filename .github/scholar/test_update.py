"""Offline tests for update.py. Run: python -m unittest discover -s .github/scholar -v"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import update as U  # noqa: E402

FIXTURES = HERE / "fixtures"
PUBS_HTML = HERE.parents[1] / "publications.html"
TODAY = dt.date(2026, 12, 29)


def sample_profile():
    return U.parse_profile((FIXTURES / "profile_sample.html").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, url, status=200, text=""):
        self.url, self.status_code, self.text = url, status, text


class FakeSession:
    """Answers robots.txt and profile URLs from a dict; records what was requested."""

    def __init__(self, pages):
        self.pages, self.requested = pages, []

    def get(self, url, timeout=None):
        self.requested.append(url)
        answer = self.pages.get(url, (404, ""))
        if isinstance(answer, list):  # successive answers for retries
            answer = answer.pop(0)
        status, text = answer
        return FakeResponse(url, status, text)


class RobotsTests(unittest.TestCase):
    ROBOTS = """
User-agent: Googlebot
Disallow: /

User-agent: *
Disallow: /search
Disallow: /citations?
Allow: /citations?user=
Disallow: /citations?*cstart=
"""

    def setUp(self):
        self.groups = U.parse_robots(self.ROBOTS)

    def test_profile_page_allowed_for_star(self):
        self.assertTrue(U.robots_allows(self.groups, "/citations?user=X&hl=en"))
        self.assertTrue(U.robots_allows(self.groups, "/citations?user=X&hl=en&pagesize=100"))

    def test_longer_disallow_beats_shorter_allow(self):
        self.assertFalse(U.robots_allows(self.groups, "/citations?user=X&hl=en&cstart=20"))
        self.assertFalse(U.robots_allows(self.groups, "/citations?view_op=search_authors"))

    def test_named_agent_group_does_not_apply_to_others(self):
        self.assertTrue(U.robots_allows(self.groups, "/citations?user=X"))
        self.assertFalse(U.robots_allows(self.groups, "/citations?user=X", agent="Googlebot"))

    def test_tie_goes_to_allow_and_dollar_anchors(self):
        groups = U.parse_robots("User-agent: *\nDisallow: /a\nAllow: /a\nDisallow: /*.pdf$")
        self.assertTrue(U.robots_allows(groups, "/a/b"))
        self.assertFalse(U.robots_allows(groups, "/x.pdf"))
        self.assertTrue(U.robots_allows(groups, "/x.pdf?download=1"))

    def test_empty_disallow_and_merged_groups(self):
        self.assertTrue(U.robots_allows(U.parse_robots("User-agent: *\nDisallow:"), "/anything"))
        groups = U.parse_robots("User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b")
        self.assertFalse(U.robots_allows(groups, "/a"))
        self.assertFalse(U.robots_allows(groups, "/b"))

    def test_choose_url_prefers_pagesize_when_allowed(self):
        session = FakeSession({f"{U.BASE}/robots.txt": (200, self.ROBOTS)})
        self.assertEqual(U.choose_profile_url(session), U.CANDIDATE_URLS[0])

    def test_choose_url_falls_back_when_pagesize_disallowed(self):
        robots = self.ROBOTS + "Disallow: /citations?*pagesize=\n"
        session = FakeSession({f"{U.BASE}/robots.txt": (200, robots)})
        self.assertEqual(U.choose_profile_url(session), U.PROFILE_URL)

    def test_choose_url_refuses_when_profiles_disallowed(self):
        session = FakeSession({f"{U.BASE}/robots.txt": (200, "User-agent: *\nDisallow: /citations")})
        with self.assertRaises(PermissionError):
            U.choose_profile_url(session)

    def test_missing_robots_allows_but_server_error_blocks(self):
        self.assertEqual(U.choose_profile_url(FakeSession({})), U.CANDIDATE_URLS[0])  # 404
        with self.assertRaises(U.Blocked):
            U.choose_profile_url(FakeSession({f"{U.BASE}/robots.txt": (503, "")}))


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.profile = sample_profile()

    def test_identity(self):
        self.assertEqual(self.profile["name"], "Nitin Lohan")
        self.assertTrue(self.profile["affiliation"].startswith("G. L. Bajaj"))

    def test_metrics(self):
        m = self.profile["metrics"]
        self.assertEqual(m["citations"], {"all": 44, "recent": 44})
        self.assertEqual(m["h_index"], {"all": 4, "recent": 4})
        self.assertEqual(m["i10_index"], {"all": 2, "recent": 2})
        self.assertEqual(m["recent_since"], 2021)

    def test_citations_per_year_fills_missing_years_with_zero(self):
        self.assertEqual(self.profile["citations_per_year"], [
            {"year": 2024, "citations": 0}, {"year": 2025, "citations": 17}, {"year": 2026, "citations": 27}])

    def test_histogram_from_z_index_markup(self):
        html = ('<span class="gsc_g_t">2023</span><span class="gsc_g_t">2024</span><span class="gsc_g_t">2025</span>'
                '<a class="gsc_g_a" href="javascript:void(0)" style="z-index:3"><span class="gsc_g_al">1</span></a>'
                '<a class="gsc_g_a" href="javascript:void(0)" style="z-index:1"><span class="gsc_g_al">9</span></a>')
        soup = U.BeautifulSoup(html, "html.parser")
        self.assertEqual(U._parse_histogram(soup), [
            {"year": 2023, "citations": 1}, {"year": 2024, "citations": 0}, {"year": 2025, "citations": 9}])

    def test_publication_rows(self):
        pubs = self.profile["publications"]
        self.assertEqual(len(pubs), 7)
        first = pubs[0]
        self.assertTrue(first["title"].startswith("Analyzing an extreme rainfall event"))
        self.assertEqual(first["authors"], "N Lohan, S Kumar, V Singh, RP Gupta, G Tiwari")
        self.assertEqual(first["venue"], "Sustainability 17 (5), 2115")  # hidden ", 2025" removed
        self.assertEqual((first["year"], first["citations"]), (2025, 15))
        self.assertTrue(first["url"].startswith("https://scholar.google.com/citations?view_op=view_citation"))
        self.assertEqual(first["cites_url"], "https://scholar.google.com/scholar?oi=bibs&hl=en&cites=111")

    def test_uncited_paper_has_no_citation_link(self):
        atmosphere = self.profile["publications"][5]
        self.assertEqual(atmosphere["citations"], 0)
        self.assertIsNone(atmosphere["cites_url"])

    def test_links_outside_scholar_are_dropped(self):
        self.assertIsNone(U._link("https://evil.example/x"))
        self.assertIsNone(U._link("javascript:alert(1)"))
        self.assertEqual(U._link("/citations?x=1"), "https://scholar.google.com/citations?x=1")

    def test_wrong_page_raises(self):
        with self.assertRaises(U.ParseError):
            U.parse_profile("<html><body><p>Hello</p></body></html>")
        with self.assertRaises(U.ParseError):
            U.parse_profile('<div id="gsc_prf_in">Nitin Lohan</div>')  # no citation table


class BlockDetectionTests(unittest.TestCase):
    def test_captcha_page(self):
        text = (FIXTURES / "captcha.html").read_text(encoding="utf-8")
        self.assertTrue(U.looks_blocked(FakeResponse(U.PROFILE_URL, 200, text)))

    def test_sorry_redirect(self):
        self.assertTrue(U.looks_blocked(FakeResponse("https://www.google.com/sorry/index?continue=x", 200, "")))

    def test_profile_page_mentioning_captcha_is_not_blocked(self):
        text = '<table id="gsc_rsb_st"></table><script>var gs_captcha_cb=1;</script>'
        self.assertFalse(U.looks_blocked(FakeResponse(U.PROFILE_URL, 200, text)))

    def test_fetch_retries_then_succeeds(self):
        good = (FIXTURES / "profile_sample.html").read_text(encoding="utf-8")
        session = FakeSession({U.PROFILE_URL: [(429, ""), (200, good)]})
        with mock.patch.object(U, "RETRY_WAITS", (0, 0)):
            self.assertEqual(U.fetch(session, U.PROFILE_URL).status_code, 200)
        self.assertEqual(len(session.requested), 2)

    def test_fetch_gives_up_with_blocked(self):
        captcha = (FIXTURES / "captcha.html").read_text(encoding="utf-8")
        session = FakeSession({U.PROFILE_URL: [(429, ""), (200, captcha), (429, "")]})
        with mock.patch.object(U, "RETRY_WAITS", (0, 0)), self.assertRaises(U.Blocked):
            U.fetch(session, U.PROFILE_URL)


class MatchingTests(unittest.TestCase):
    def test_normalisation(self):
        self.assertEqual(U.norm_title("Storm ‘Amphan’ – WRF-ARW, 1951–2025"),
                         U.norm_title("Storm 'Amphan' - WRF ARW 1951-2025"))
        self.assertEqual(U.norm_title("Hovmöller"), "hovmoller")

    def test_title_variants(self):
        site = "Analyzing an extreme rainfall event in Himachal Pradesh, India, to contribute to sustainable development"
        self.assertTrue(U.titles_match(site, site.title() + ". Sustainability 17: 2115"))
        self.assertFalse(U.titles_match(site, "Diagnostic study of thunderstorms over Uttar Pradesh, India"))

    def test_link_to_real_publications_page(self):
        cards = U.site_cards(PUBS_HTML.read_text(encoding="utf-8"))
        self.assertEqual(len(cards), 12)
        site = U.link_to_site(sample_profile()["publications"], cards)
        by_id = site["by_id"]
        self.assertEqual(by_id["sus2025"]["citations"], 20)  # 15 + 5 from the duplicate entry
        self.assertEqual(by_id["sus2025"]["entries"], 2)
        self.assertEqual(by_id["sus2025"]["cites_url"], "https://scholar.google.com/scholar?oi=bibs&hl=en&cites=111")
        self.assertEqual(by_id["gnhr2025"]["citations"], 12)
        self.assertEqual(by_id["chap2025"]["citations"], 8)
        self.assertEqual(by_id["jigu2024"]["citations"], 2)
        self.assertEqual(by_id["atm2026"]["citations"], 0)
        self.assertEqual([p["title"] for p in site["new"]],
                         ["Synthetic test entry: a paper that is on Scholar but not yet on the website"])
        self.assertIn("ese2025", site["not_on_scholar"])
        self.assertNotIn("sus2025", site["not_on_scholar"])
        self.assertEqual(site["publication_count"], 13)


class WriteDecisionTests(unittest.TestCase):
    def data(self, updated="2026-12-29", citations=44):
        return {"updated": updated, "metrics": {"citations": {"all": citations}}}

    def test_rules(self):
        self.assertTrue(U.should_write(self.data(), None, TODAY))
        self.assertFalse(U.should_write(self.data(), self.data("2026-12-25"), TODAY))
        self.assertTrue(U.should_write(self.data(), self.data("2026-12-22"), TODAY))  # weekly refresh
        self.assertTrue(U.should_write(self.data(citations=45), self.data("2026-12-28"), TODAY))


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_path = Path(self.tmp.name) / "scholar.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *extra):
        args = ["--data", str(self.data_path), "--today", TODAY.isoformat(), *extra]
        with mock.patch("sys.stdout"):
            return U.main(args)

    def save_existing(self, updated):
        self.data_path.write_text(json.dumps({"updated": updated, "metrics": {}}), encoding="utf-8")

    def test_writes_json_from_saved_page(self):
        self.assertEqual(self.run_main("--html", str(FIXTURES / "profile_sample.html")), 0)
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["updated"], "2026-12-29")
        self.assertEqual(data["metrics"]["h_index"]["all"], 4)
        self.assertEqual(data["site"]["by_id"]["sus2025"]["citations"], 20)
        self.assertEqual(data["publications"][0]["site_id"], "sus2025")

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_main("--html", str(FIXTURES / "profile_sample.html"), "--dry-run"), 0)
        self.assertFalse(self.data_path.exists())

    def test_full_fetch_path_with_fake_network(self):
        good = (FIXTURES / "profile_sample.html").read_text(encoding="utf-8")
        session = FakeSession({f"{U.BASE}/robots.txt": (200, RobotsTests.ROBOTS), U.CANDIDATE_URLS[0]: (200, good)})
        with mock.patch.object(U, "make_session", return_value=session):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(session.requested, [f"{U.BASE}/robots.txt", U.CANDIDATE_URLS[0]])
        self.assertTrue(self.data_path.exists())

    def test_blocked_keeps_recent_data(self):
        self.save_existing("2026-12-19")
        before = self.data_path.read_text(encoding="utf-8")
        with mock.patch.object(U, "choose_profile_url", side_effect=U.Blocked("HTTP 429")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), before)

    def test_blocked_with_old_or_missing_data_fails(self):
        with mock.patch.object(U, "choose_profile_url", side_effect=U.Blocked("HTTP 429")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 1)  # no data at all
            self.save_existing("2026-11-01")
            self.assertEqual(self.run_main(), 1)  # 58 days old

    def test_robots_refusal_and_layout_change_fail(self):
        with mock.patch.object(U, "choose_profile_url", side_effect=PermissionError("disallowed")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.run_main("--html", str(FIXTURES / "captcha.html")), 1)


if __name__ == "__main__":
    unittest.main()
