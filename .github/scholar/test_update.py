"""Offline tests for update.py. Run: python -m unittest discover -s .github/scholar -v"""

import contextlib
import datetime as dt
import io
import json
import os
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
NOW = dt.datetime(2026, 12, 29, 6, 0, tzinfo=dt.timezone.utc)  # 11:30 in India


def sample_profile():
    return U.parse_profile((FIXTURES / "profile_sample.html").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, url, status=200, text=""):
        self.url, self.status_code, self.text = url, status, text

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Answers robots.txt and profile URLs from a dict; records what was requested."""

    def __init__(self, pages):
        self.pages, self.requested = pages, []

    def get(self, url, timeout=None, params=None):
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

    def allowed(self, pages):
        with contextlib.redirect_stdout(io.StringIO()):
            return U.allowed_profile_urls(FakeSession(pages))

    def test_allowed_urls_plain_profile_first(self):
        urls = self.allowed({f"{U.BASE}/robots.txt": (200, self.ROBOTS)})
        self.assertEqual(urls, [U.PROFILE_URL, U.PROFILE_URL + "&pagesize=100"])

    def test_pagesize_dropped_when_disallowed(self):
        robots = self.ROBOTS + "Disallow: /citations?*pagesize=\n"
        self.assertEqual(self.allowed({f"{U.BASE}/robots.txt": (200, robots)}), [U.PROFILE_URL])

    def test_refuses_when_profiles_disallowed(self):
        with self.assertRaises(PermissionError):
            self.allowed({f"{U.BASE}/robots.txt": (200, "User-agent: *\nDisallow: /citations")})

    def test_missing_robots_allows_but_server_error_blocks(self):
        self.assertEqual(self.allowed({}), U.CANDIDATE_URLS)  # robots.txt 404
        with self.assertRaises(U.Blocked):
            self.allowed({f"{U.BASE}/robots.txt": (503, "")})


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

    def test_server_errors_are_retried(self):
        good = (FIXTURES / "profile_sample.html").read_text(encoding="utf-8")
        session = FakeSession({U.PROFILE_URL: [(503, ""), (200, good)]})
        with mock.patch.object(U, "RETRY_WAITS", (0, 0)):
            self.assertEqual(U.fetch(session, U.PROFILE_URL).status_code, 200)
        self.assertEqual(len(session.requested), 2)

    def test_refusals_are_not_retried(self):
        captcha = (FIXTURES / "captcha.html").read_text(encoding="utf-8")
        for answer in ((403, "<title>Sorry...</title><p>We're sorry...</p>"), (429, ""), (200, captcha)):
            session = FakeSession({U.PROFILE_URL: [answer, (200, "should not be requested")]})
            with mock.patch.object(U, "RETRY_WAITS", (0, 0)), self.assertRaises(U.Blocked) as caught:
                U.fetch(session, U.PROFILE_URL)
            self.assertEqual(len(session.requested), 1)
        self.assertIn("challenge page", str(caught.exception))

    def test_refusal_message_shows_status_and_title(self):
        session = FakeSession({U.PROFILE_URL: (403, "<html><title>Sorry...</title><body>We're sorry...</body></html>")})
        with self.assertRaises(U.Blocked) as caught:
            U.fetch(session, U.PROFILE_URL)
        self.assertIn("HTTP 403", str(caught.exception))
        self.assertIn("Sorry...", str(caught.exception))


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


class SerpApiTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((FIXTURES / "serpapi_sample.json").read_text(encoding="utf-8"))

    def test_parse(self):
        profile = U.parse_serpapi(self.data)
        self.assertEqual(profile["name"], "Nitin Lohan")
        self.assertEqual(profile["metrics"]["citations"], {"all": 44, "recent": 44})
        self.assertEqual(profile["metrics"]["i10_index"], {"all": 2, "recent": 2})
        self.assertEqual(profile["metrics"]["recent_since"], 2021)
        self.assertEqual(profile["citations_per_year"], [{"year": 2025, "citations": 17}, {"year": 2026, "citations": 27}])
        first, last = profile["publications"][0], profile["publications"][-1]
        self.assertEqual(first["venue"], "Sustainability 17 (5), 2115")  # trailing ", 2025" removed
        self.assertEqual((first["year"], first["citations"]), (2025, 15))
        self.assertEqual(first["cites_url"], "https://scholar.google.com/scholar?oi=bibs&hl=en&cites=111")
        self.assertEqual((last["citations"], last["cites_url"]), (0, None))

    def test_venue_without_year_and_page_numbers_kept(self):
        self.data["articles"][0].update({"year": "", "publication": "Frontiers in Environmental Science 14, 1905601, 0"})
        self.data["articles"][1].update({"publication": "Physics and Chemistry of the Earth, Parts A/B/C, 104914"})
        pubs = U.parse_serpapi(self.data)["publications"]
        self.assertEqual((pubs[0]["venue"], pubs[0]["year"]), ("Frontiers in Environmental Science 14, 1905601", None))
        self.assertEqual(pubs[1]["venue"], "Physics and Chemistry of the Earth, Parts A/B/C, 104914")

    def test_missing_table_raises(self):
        self.data["cited_by"] = {}
        with self.assertRaises(U.ParseError):
            U.parse_serpapi(self.data)


class SyncDateTests(unittest.TestCase):
    def test_last_sync_prefers_the_timestamp_and_reads_older_files(self):
        self.assertEqual(U.last_sync({"checked_at": "2026-12-31T07:20:11Z", "updated": "2026-12-29"}),
                         dt.datetime(2026, 12, 31, 7, 20, 11, tzinfo=dt.timezone.utc))
        self.assertEqual(U.india_day(U.last_sync({"updated": "2026-12-29"})), dt.date(2026, 12, 29))
        self.assertIsNone(U.last_sync(None))
        self.assertIsNone(U.last_sync({"checked_at": "nonsense"}))

    def test_the_day_follows_indian_time(self):
        self.assertEqual(U.india_day(dt.datetime(2026, 12, 29, 18, 29, tzinfo=dt.timezone.utc)), dt.date(2026, 12, 29))
        self.assertEqual(U.india_day(dt.datetime(2026, 12, 29, 18, 30, tzinfo=dt.timezone.utc)), dt.date(2026, 12, 30))


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_path = Path(self.tmp.name) / "scholar.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *extra, env=None, now=NOW):
        args = ["--data", str(self.data_path), "--now", now.isoformat(), *extra]
        self.output = io.StringIO()
        with mock.patch.dict(os.environ, env or {"SERPAPI_KEY": ""}), contextlib.redirect_stdout(self.output):
            return U.main(args)

    def save_existing(self, checked_at):
        self.data_path.write_text(json.dumps({"checked_at": checked_at, "updated": checked_at[:10], "metrics": {}}),
                                  encoding="utf-8")

    def saved(self):
        return json.loads(self.data_path.read_text(encoding="utf-8"))

    def test_writes_json_from_saved_page(self):
        self.assertEqual(self.run_main("--html", str(FIXTURES / "profile_sample.html")), 0)
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["checked_at"], "2026-12-29T06:00:00Z")
        self.assertEqual(data["updated"], "2026-12-29")
        self.assertEqual(data["metrics"]["h_index"]["all"], 4)
        self.assertEqual(data["site"]["by_id"]["sus2025"]["citations"], 20)
        self.assertEqual(data["publications"][0]["site_id"], "sus2025")

    def test_unchanged_day_still_moves_the_sync_time(self):
        page = ("--html", str(FIXTURES / "profile_sample.html"))
        self.run_main(*page)
        self.assertEqual(self.run_main(*page, now=NOW + dt.timedelta(days=2)), 0)
        self.assertEqual(self.saved()["checked_at"], "2026-12-31T06:00:00Z")
        self.assertEqual(self.saved()["updated"], "2026-12-29")  # the numbers did not move
        self.assertIn("no change since 2026-12-29", self.output.getvalue())

    def test_changed_numbers_move_both_dates(self):
        page = ("--html", str(FIXTURES / "profile_sample.html"))
        self.run_main(*page)
        older = self.saved()
        older["metrics"]["citations"]["all"] = 43
        self.data_path.write_text(json.dumps(older), encoding="utf-8")
        self.run_main(*page, now=NOW + dt.timedelta(days=2))
        self.assertEqual(self.saved()["updated"], "2026-12-31")
        self.assertIn("data changed", self.output.getvalue())

    def test_second_scheduled_run_of_a_day_contacts_nobody(self):
        self.save_existing("2026-12-29T01:30:00Z")
        before = self.data_path.read_text(encoding="utf-8")
        with mock.patch.object(U, "make_session", side_effect=AssertionError("no request expected")):
            self.assertEqual(self.run_main("--skip-if-synced-today", env={"SERPAPI_KEY": "k"}), 0)
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), before)
        self.assertIn("Already synced today, at 29 Dec 2026, 07:00 IST", self.output.getvalue())

    def test_scheduled_run_syncs_on_a_new_indian_day(self):
        self.save_existing("2026-12-29T01:30:00Z")
        next_day = dt.datetime(2026, 12, 29, 18, 45, tzinfo=dt.timezone.utc)  # 00:15 on 30 Dec in India
        self.assertEqual(self.run_main("--skip-if-synced-today", "--html", str(FIXTURES / "profile_sample.html"),
                                       now=next_day), 0)
        self.assertEqual(self.saved()["checked_at"], "2026-12-29T18:45:00Z")

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_main("--html", str(FIXTURES / "profile_sample.html"), "--dry-run"), 0)
        self.assertFalse(self.data_path.exists())

    def test_direct_path_reads_plain_profile_only(self):
        good = (FIXTURES / "profile_sample.html").read_text(encoding="utf-8")
        session = FakeSession({f"{U.BASE}/robots.txt": (200, RobotsTests.ROBOTS), U.PROFILE_URL: (200, good)})
        with mock.patch.object(U, "make_session", return_value=session):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(session.requested, [f"{U.BASE}/robots.txt", U.PROFILE_URL])
        self.assertTrue(self.data_path.exists())

    def test_twenty_rows_fetch_the_longer_list(self):
        good = (FIXTURES / "profile_sample.html").read_text(encoding="utf-8")
        row_start = good.index('<tr class="gsc_a_tr">')
        row_end = good.index("</tr>", row_start) + len("</tr>")
        row = good[row_start:row_end]
        rows = "".join(row.replace("Analyzing an extreme", f"Paper {i} analyzing an extreme") for i in range(20))
        twenty = good[:row_start] + rows + good[good.index("</tbody></table>\n</body>"):]
        session = FakeSession({f"{U.BASE}/robots.txt": (200, RobotsTests.ROBOTS),
                               U.PROFILE_URL: (200, twenty), U.PROFILE_URL + "&pagesize=100": (200, good)})
        with mock.patch.object(U, "make_session", return_value=session):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(session.requested[-1], U.PROFILE_URL + "&pagesize=100")
        self.assertEqual(len(json.loads(self.data_path.read_text(encoding="utf-8"))["publications"]), 7)

    def test_blocked_keeps_recent_data(self):
        self.save_existing("2026-12-26T06:00:00Z")  # 3 days ago
        before = self.data_path.read_text(encoding="utf-8")
        with mock.patch.object(U, "read_direct", side_effect=U.Blocked("HTTP 403")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), before)
        self.assertIn("SERPAPI_KEY", self.output.getvalue())  # tells the owner what to do

    def test_blocked_with_old_or_missing_data_fails(self):
        with mock.patch.object(U, "read_direct", side_effect=U.Blocked("HTTP 403")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 1)  # no data at all
            self.save_existing("2026-12-25T06:00:00Z")
            self.assertEqual(self.run_main(), 1)  # 4 days ago
            self.assertIn("The last sync was 4 days ago", self.output.getvalue())

    def test_robots_refusal_and_layout_change_fail(self):
        with mock.patch.object(U, "read_direct", side_effect=PermissionError("disallowed")), \
                mock.patch.object(U, "make_session"):
            self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.run_main("--html", str(FIXTURES / "captcha.html")), 1)

    def test_serpapi_is_used_when_key_is_set_and_key_never_printed(self):
        payload = (FIXTURES / "serpapi_sample.json").read_text(encoding="utf-8")
        session = FakeSession({U.SERPAPI_URL: (200, payload)})
        with mock.patch.object(U, "make_session", return_value=session):
            self.assertEqual(self.run_main(env={"SERPAPI_KEY": "secret-key-123"}), 0)
        self.assertEqual(session.requested, [U.SERPAPI_URL])  # Scholar itself is not contacted
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["site"]["by_id"]["sus2025"]["citations"], 15)
        self.assertNotIn("secret-key-123", self.output.getvalue())

    def test_serpapi_error_is_reported_without_the_key(self):
        error = json.dumps({"error": "Invalid API key. Your API key should be here: secret-key-123"})
        session = FakeSession({U.SERPAPI_URL: (401, error)})
        with mock.patch.object(U, "make_session", return_value=session):
            self.assertEqual(self.run_main(env={"SERPAPI_KEY": "secret-key-123"}), 1)
        self.assertIn("SerpApi HTTP 401", self.output.getvalue())
        self.assertNotIn("secret-key-123", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
