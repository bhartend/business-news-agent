import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _install_stub_modules() -> None:
    """Install minimal stubs for optional third-party dependencies so tests run offline."""
    if "feedparser" not in sys.modules:
        sys.modules["feedparser"] = types.SimpleNamespace(parse=lambda *a, **kw: None)

    if "bs4" not in sys.modules:
        bs4_mod = types.ModuleType("bs4")
        bs4_mod.BeautifulSoup = object
        sys.modules["bs4"] = bs4_mod

    if "google" not in sys.modules:
        google_mod = types.ModuleType("google")
        sys.modules["google"] = google_mod
    if "google.genai" not in sys.modules:
        genai_mod = types.ModuleType("google.genai")
        genai_mod.Client = object
        sys.modules["google.genai"] = genai_mod
        sys.modules["google"].genai = genai_mod
    if "google.oauth2" not in sys.modules:
        oauth2_mod = types.ModuleType("google.oauth2")
        sys.modules["google.oauth2"] = oauth2_mod
    if "google.oauth2.service_account" not in sys.modules:
        sa_mod = types.ModuleType("google.oauth2.service_account")
        sa_mod.Credentials = types.SimpleNamespace(from_service_account_info=lambda *a, **kw: object())
        sys.modules["google.oauth2.service_account"] = sa_mod

    if "googleapiclient" not in sys.modules:
        gapi_mod = types.ModuleType("googleapiclient")
        sys.modules["googleapiclient"] = gapi_mod
    if "googleapiclient.discovery" not in sys.modules:
        disc_mod = types.ModuleType("googleapiclient.discovery")
        disc_mod.build = lambda *a, **kw: None
        sys.modules["googleapiclient.discovery"] = disc_mod

    if "youtube_transcript_api" not in sys.modules:
        yt_mod = types.ModuleType("youtube_transcript_api")
        yt_mod.YouTubeTranscriptApi = object
        sys.modules["youtube_transcript_api"] = yt_mod

    if "gspread" not in sys.modules:
        gspread_mod = types.ModuleType("gspread")
        gspread_mod.Client = object
        gspread_mod.Worksheet = object
        gspread_mod.Spreadsheet = object
        gspread_mod.authorize = lambda creds: None
        sys.modules["gspread"] = gspread_mod
    if "gspread.exceptions" not in sys.modules:
        exc_mod = types.ModuleType("gspread.exceptions")

        class APIError(Exception):
            pass

        exc_mod.APIError = APIError
        sys.modules["gspread.exceptions"] = exc_mod


_install_stub_modules()

import fetch_news_digest as fnd  # noqa: E402
import sync_to_sheets as sts  # noqa: E402


class TestAliasAndNormalization(unittest.TestCase):
    def test_canonicalize_confirmed_aliases(self):
        cases = {
            "BEL": "BEL",
            "Bharat Electronics": "BEL",
            "BEL (Bharat Electronics)": "BEL",
            "Bharat Electronics Limited (BEL)": "BEL",
            "SBI": "SBI",
            "SBIN": "SBI",
            "State Bank of India": "SBI",
            "State Bank of India (SBI)": "SBI",
            "YES Bank": "Yes Bank",
            "Yes Bank": "Yes Bank",
            "YESBANK": "Yes Bank",
            "ADANIPOWER": "Adani Power",
            "Adani Power": "Adani Power",
            "Sundaram Clayton": "Sundaram-Clayton",
            "Sundaram-Clayton": "Sundaram-Clayton",
            "Bondata Engineering": "Bondada Engineering",
            "Svatanra Microfin": "Svatantra Microfin",
            "Svatanra": "Svatantra Microfin",
            "IIF Finance": "IIFL Finance",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(fnd.canonicalize_ticker(raw), expected)

    def test_unverified_ipo_names_not_aliased(self):
        self.assertEqual(fnd.canonicalize_ticker("Ujin Pharma"), "Ujin Pharma")
        self.assertEqual(fnd.canonicalize_ticker("Appl Containers"), "Appl Containers")
        self.assertNotIn("ujin pharma", fnd.ALIAS_MAP)
        self.assertNotIn("appl containers", fnd.ALIAS_MAP)

    def test_pre_llm_transcript_alias_normalization(self):
        sample = (
            "Bondata Engineering won an order; Svatanra Microfin and Svatanra grew; "
            "IIF Finance, Sundaram Clayton, ADANIPOWER, YESBANK, SBIN in focus. "
            "Ujin Pharma and Appl Containers listed."
        )
        out = fnd.normalize_transcript_aliases(sample)
        self.assertIn("Bondada Engineering won an order", out)
        self.assertIn("Svatantra Microfin and Svatantra Microfin grew", out)
        self.assertNotIn("Microfin Microfin", out)
        self.assertIn("IIFL Finance", out)
        self.assertIn("Sundaram-Clayton", out)
        self.assertIn("Adani Power", out)
        self.assertIn("Yes Bank", out)
        self.assertIn("SBI in focus", out)
        self.assertIn("Ujin Pharma", out)
        self.assertIn("Appl Containers", out)

    def test_normalize_speaker(self):
        self.assertEqual(fnd.normalize_speaker(None), "N/A")
        self.assertEqual(fnd.normalize_speaker(""), "N/A")
        self.assertEqual(fnd.normalize_speaker("unknown"), "N/A")
        self.assertEqual(fnd.normalize_speaker("  Anil   Singhvi "), "Anil Singhvi")

    def test_normalize_asset_class(self):
        self.assertEqual(fnd.normalize_asset_class("Global Equity", "Apple"), "Global Equity")
        self.assertEqual(fnd.normalize_asset_class("indian ipo", "Swara Baby"), "Indian IPO")
        self.assertEqual(fnd.normalize_asset_class("", "Nifty 50"), "Index")
        self.assertEqual(fnd.normalize_asset_class("", "Nvidia"), "Global Equity")
        self.assertEqual(fnd.normalize_asset_class("", "PSU Banks"), "Sector/ETF")
        self.assertEqual(fnd.normalize_asset_class("", "Atomberg IPO"), "Indian IPO")
        self.assertEqual(fnd.normalize_asset_class("", "Reliance Industries"), "Indian Equity")


class TestTranscriptPreFilterAndDiagnostics(unittest.TestCase):
    def test_skip_non_market_general_news(self):
        skip_titles = [
            "Amritsar Weather: घने कोहरे से शहर में छाई धुंध, विजिबिलिटी कम",
            "IND vs SL 2nd T20I Match LIVE | Full Match Coverage",
            "दिल्ली: तिलक नगर फायरिंग पर स्थानीय लोगों व चश्मदीदों के बयान",
            "LIVE: अखिलेश यादव पर Keshav Maurya का हमला, 2027 चुनाव को लेकर बयान",
        ]
        for title in skip_titles:
            with self.subTest(title=title):
                self.assertTrue(fnd.should_skip_transcript(title))

    def test_keep_market_clips_even_with_politics_or_pronoun_it(self):
        keep_titles = [
            "Banking Reforms Bill लोकसभा में पेश, PSU Banks में FDI Limit बढ़ाकर 49%",
            "BJP Election Win Impact On Stock Market & Nifty Tomorrow",
            "Did It Trigger A Crash? Why Weather Stocks Moved Today",
            "Bazaar Agle Hafte | Next Week's Market Outlook with Anil Singhvi",
        ]
        for title in keep_titles:
            with self.subTest(title=title):
                self.assertFalse(fnd.should_skip_transcript(title))

    def test_transcript_error_not_masked_by_legacy_fallback(self):
        class IpBlocked(Exception):
            pass

        class FakeApi:
            def list(self, video_id):
                raise IpBlocked("blocked")

        with mock.patch.object(fnd, "YouTubeTranscriptApi", FakeApi):
            text, status, err = fnd.fetch_video_transcript_with_status("abc123")
        self.assertEqual((text, status, err), ("", "error", "IpBlocked"))

    def test_legacy_get_transcript_fallback_on_missing_list(self):
        class LegacyApi:
            def list(self, video_id):
                raise AttributeError("legacy")

            @staticmethod
            def get_transcript(video_id, languages=None):
                return [{"text": "Hello"}, {"text": "world"}]

        with mock.patch.object(fnd, "YouTubeTranscriptApi", LegacyApi):
            text, status, err = fnd.fetch_video_transcript_with_status("abc123")
        self.assertEqual((text, status, err), ("Hello world", "ok", ""))

    def test_format_transcript_stats(self):
        stats = fnd.new_transcript_stats()
        stats["ok"] = 2
        stats["skipped_non_market"] = 5
        stats["skipped_circuit_open"] = 4
        stats["error"] = 3
        stats["errors"]["IpBlocked"] = 2
        stats["errors"]["NoTranscriptFound"] = 1
        rendered = fnd.format_transcript_stats(stats)
        self.assertIn("ok=2", rendered)
        self.assertIn("skipped_non_market=5", rendered)
        self.assertIn("skipped_circuit_open=4", rendered)
        self.assertIn("IpBlocked=2", rendered)
        self.assertIn("NoTranscriptFound=1", rendered)


class TestTranscriptCircuitBreaker(unittest.TestCase):
    def _fake_youtube(self, video_specs):
        items = [
            {
                "snippet": {
                    "publishedAt": f"{fnd.TODAY_IST.isoformat()}T09:00:00Z",
                    "resourceId": {"videoId": vid},
                    "title": title,
                    "description": desc,
                }
            }
            for vid, title, desc in video_specs
        ]

        class FakeRequest:
            def __init__(self, payload):
                self._payload = payload

            def execute(self):
                return self._payload

        class FakePlaylistItems:
            def list(self, **kwargs):
                return FakeRequest({"items": items})

        return types.SimpleNamespace(playlistItems=lambda: FakePlaylistItems())

    def test_threshold_env_parsing(self):
        self.assertEqual(fnd.resolve_yt_breaker_threshold(""), 3)
        self.assertEqual(fnd.resolve_yt_breaker_threshold("5"), 5)
        self.assertEqual(fnd.resolve_yt_breaker_threshold("0"), 3)
        self.assertEqual(fnd.resolve_yt_breaker_threshold("bad"), 3)
        with mock.patch.dict(os.environ, {"YT_TRANSCRIPT_BREAKER_THRESHOLD": "2"}, clear=False):
            self.assertEqual(fnd.TranscriptCircuitBreaker().threshold, 2)

    def test_opens_after_three_consecutive_blocks_and_warns_once(self):
        breaker = fnd.TranscriptCircuitBreaker(threshold=3)
        buf = io.StringIO()
        with redirect_stdout(buf):
            breaker.record_result("error", "RequestBlocked")
            breaker.record_result("error", "IpBlocked")
            self.assertFalse(breaker.is_open)
            breaker.record_result("error", "RequestBlocked")
            self.assertTrue(breaker.is_open)
            breaker.record_result("error", "IpBlocked")
        expected_msg = (
            "YouTube transcript circuit-breaker OPEN (RequestBlocked): "
            "skipping remaining transcript fetches for this run."
        )
        self.assertEqual(buf.getvalue().count(expected_msg), 1)

    def test_resets_consecutive_count_on_ok_empty_or_other_errors(self):
        breaker = fnd.TranscriptCircuitBreaker(threshold=3)
        breaker.record_result("error", "RequestBlocked")
        breaker.record_result("error", "IpBlocked")
        breaker.record_result("ok", "")
        self.assertEqual(breaker.consecutive_blocks, 0)
        self.assertFalse(breaker.is_open)

        breaker.record_result("error", "RequestBlocked")
        breaker.record_result("error", "VideoUnplayable")
        self.assertEqual(breaker.consecutive_blocks, 0)
        self.assertFalse(breaker.is_open)

        breaker.record_result("error", "IpBlocked")
        breaker.record_result("error", "RequestBlocked")
        breaker.record_result("empty", "")
        self.assertEqual(breaker.consecutive_blocks, 0)
        self.assertFalse(breaker.is_open)

    def test_get_todays_videos_skips_remaining_across_channels_when_open(self):
        ch1 = self._fake_youtube([
            ("v1", "Market Close Nifty", "Desc #NIFTY"),
            ("v2", "Stock Picks Today", "Desc #BEL"),
            ("v3", "IPO Update India", "Desc #IPO"),
            ("v4", "Earnings Preview", "Desc #TCS"),
        ])
        ch2 = self._fake_youtube([
            ("v5", "Bank Nifty Outlook", "Desc #BANKNIFTY"),
        ])
        stats1 = fnd.new_transcript_stats()
        stats2 = fnd.new_transcript_stats()
        breaker = fnd.TranscriptCircuitBreaker(threshold=3)

        fetch_calls = []

        def fake_fetch(vid):
            fetch_calls.append(vid)
            return "", "error", "RequestBlocked" if vid != "v2" else "IpBlocked"

        buf = io.StringIO()
        with (
            mock.patch.object(fnd, "get_uploads_playlist_id", return_value="pl_1"),
            mock.patch.object(fnd, "fetch_video_transcript_with_status", side_effect=fake_fetch),
            redirect_stdout(buf),
        ):
            vids1 = fnd.get_todays_videos(
                ch1, "@ZeeBusiness", transcript_stats=stats1, circuit_breaker=breaker
            )
            vids2 = fnd.get_todays_videos(
                ch2, "@CNBCAwaaz", transcript_stats=stats2, circuit_breaker=breaker
            )

        self.assertEqual(fetch_calls, ["v1", "v2", "v3"])
        self.assertEqual(stats1["error"], 3)
        self.assertEqual(stats1["skipped_circuit_open"], 1)
        self.assertEqual(stats2["error"], 0)
        self.assertEqual(stats2["skipped_circuit_open"], 1)
        self.assertEqual(vids1[3]["transcript"], "")
        self.assertEqual(vids1[3]["description"], "Desc #TCS")
        self.assertEqual(vids2[0]["transcript"], "")
        self.assertEqual(vids2[0]["description"], "Desc #BANKNIFTY")
        self.assertEqual(buf.getvalue().count("circuit-breaker OPEN"), 1)

    def test_normal_run_keeps_breaker_closed(self):
        ch = self._fake_youtube([
            ("v1", "Nifty Update", "Desc 1"),
            ("v2", "Sensex Update", "Desc 2"),
        ])
        stats = fnd.new_transcript_stats()
        breaker = fnd.TranscriptCircuitBreaker(threshold=3)

        with (
            mock.patch.object(fnd, "get_uploads_playlist_id", return_value="pl_ok"),
            mock.patch.object(
                fnd, "fetch_video_transcript_with_status", return_value=("some text", "ok", "")
            ),
        ):
            vids = fnd.get_todays_videos(
                ch, "@ETNow", transcript_stats=stats, circuit_breaker=breaker
            )

        self.assertFalse(breaker.is_open)
        self.assertEqual(stats["ok"], 2)
        self.assertEqual(stats["skipped_circuit_open"], 0)
        self.assertEqual([v["transcript"] for v in vids], ["some text", "some text"])


class TestGeminiRetryAndMerge(unittest.TestCase):
    def test_pause_constant_under_free_tier_rpm(self):
        self.assertGreaterEqual(fnd.GEMINI_CALL_PAUSE_SEC, 5)

    def test_sanitize_error_text_redacts_secrets(self):
        fake_key = "AIzaSyFakeSecretKey1234567890"
        raw = f"429 failed for url https://example.com?key={fake_key}&x=1 body {fake_key}"
        sanitized = fnd._sanitize_error_text(raw, api_key=fake_key)
        self.assertNotIn(fake_key, sanitized)
        self.assertIn("key=***", sanitized)

    def test_parse_retry_delay_seconds(self):
        msg1 = "429 RESOURCE_EXHAUSTED {'retryDelay': '4s'}"
        msg2 = "Please retry in 4.875008111s."
        msg3 = "{'retryDelay': '999s'}"
        self.assertEqual(fnd._parse_retry_delay_seconds(msg1), 5.0)
        self.assertAlmostEqual(fnd._parse_retry_delay_seconds(msg2), 5.875008111, places=5)
        self.assertEqual(fnd._parse_retry_delay_seconds(msg3), fnd.GEMINI_MAX_BACKOFF_SEC)
        self.assertIsNone(fnd._parse_retry_delay_seconds("Expecting ':' delimiter"))

    def test_generate_json_with_retry_uses_parsed_delay_and_sanitizes(self):
        fake_key = "AIzaSySuperSecretValue987654321"
        sleeps = []

        class FakeModels:
            def __init__(self):
                self.calls = 0

            def generate_content(self, model, contents):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError(
                        f"429 RESOURCE_EXHAUSTED key={fake_key} Please retry in 7.5s. 'retryDelay': '7s'"
                    )
                return types.SimpleNamespace(text='{"ok": true}')

        fake_client = types.SimpleNamespace(models=FakeModels())
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = fnd.generate_json_with_retry(
                fake_client,
                "prompt",
                attempts=3,
                api_key=fake_key,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(sleeps, [8.0])
        self.assertNotIn(fake_key, buf.getvalue())

    def test_summarize_per_source_dedups_aliases_and_keeps_global_tagged(self):
        captured_prompts = []

        def fake_generate(client, prompt):
            captured_prompts.append(prompt)
            return {
                "panelist_stock_mentions": [
                    {
                        "ticker_or_company": "Bharat Electronics Limited (BEL)",
                        "channel": "@CNBCAwaaz",
                        "stance": "Buy",
                        "target_or_levels": "N/A",
                        "rationale": "Order book",
                        "noise_vs_signal": "High Signal (fundamental catalyst)",
                        "anchor_or_panelist": "Anuj Singhal",
                        "asset_class": "Indian Equity",
                    },
                    {
                        "ticker_or_company": "BEL",
                        "channel": "@CNBCAwaaz",
                        "stance": "Watch",
                        "target_or_levels": "N/A",
                        "rationale": "Duplicate variant",
                        "noise_vs_signal": "Low Signal (intraday / anchor mention)",
                    },
                    {
                        "ticker_or_company": "Nvidia",
                        "channel": "@CNBCAwaaz",
                        "stance": "Watch",
                        "target_or_levels": "N/A",
                        "rationale": "US chip curbs",
                        "noise_vs_signal": "High Signal (fundamental catalyst)",
                        "anchor_or_panelist": "",
                        "asset_class": "Global Equity",
                    },
                ],
                "macro_and_corporate_catalysts": [],
            }

        videos = {
            "@CNBCAwaaz": [
                {
                    "channel": "@CNBCAwaaz",
                    "title": "Bondata Engineering update",
                    "description": "Svatanra Microfin talk",
                    "transcript": "IIF Finance and SBIN in focus",
                    "url": "https://www.youtube.com/watch?v=1",
                    "published_ist": "04:00 PM IST",
                }
            ]
        }
        with mock.patch.object(fnd, "generate_json_with_retry", side_effect=fake_generate):
            digest = fnd.summarize_per_source(object(), videos, [])

        # Pre-LLM aliases normalized before hitting Gemini
        self.assertIn("Bondada Engineering", captured_prompts[0])
        self.assertIn("Svatantra Microfin", captured_prompts[0])
        self.assertIn("IIFL Finance", captured_prompts[0])
        self.assertIn("SBI in focus", captured_prompts[0])

        mentions = digest["panelist_stock_mentions"]
        self.assertEqual(len(mentions), 2)
        self.assertEqual(mentions[0]["ticker_or_company"], "BEL")
        self.assertEqual(mentions[0]["anchor_or_panelist"], "Anuj Singhal")
        self.assertEqual(mentions[0]["asset_class"], "Indian Equity")
        self.assertEqual(mentions[1]["ticker_or_company"], "Nvidia")
        self.assertEqual(mentions[1]["anchor_or_panelist"], "N/A")
        self.assertEqual(mentions[1]["asset_class"], "Global Equity")


class TestSyncToSheetsColumns(unittest.TestCase):
    def test_appends_h_and_i_without_touching_a_to_g(self):
        captured = {}

        class FakeWorksheet:
            def __init__(self, name):
                self.name = name

        class FakeSpreadsheet:
            def worksheet(self, name):
                return FakeWorksheet(name)

        class FakeClient:
            def open_by_key(self, key):
                return FakeSpreadsheet()

        def fake_sync_tab(ws, date_str, new_rows, overwrite, tab_label):
            captured[tab_label] = new_rows

        digest = {
            "date": "2026-12-25",
            "market_mood_summary": "Flat session.",
            "macro_and_corporate_catalysts": [],
            "panelist_stock_mentions": [
                {
                    "ticker_or_company": "BEL",
                    "channel": "@ZeeBusiness",
                    "stance": "Buy",
                    "target_or_levels": "400",
                    "rationale": "Order win",
                    "noise_vs_signal": "High Signal (fundamental catalyst)",
                    "anchor_or_panelist": "Anil Singhvi",
                    "asset_class": "Indian Equity",
                },
                {
                    "ticker_or_company": "Nifty 50",
                    "channel": "@ETNow",
                    "stance": "Watch",
                    "target_or_levels": "25,500",
                    "rationale": "Index wrap",
                    "noise_vs_signal": "Low Signal (intraday / anchor mention)",
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            (data_dir / "2026-12-25.json").write_text(json.dumps(digest), encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with (
                    mock.patch.object(sts, "TODAY_IST", "2026-12-25"),
                    mock.patch.dict(os.environ, {"GOOGLE_SHEET_ID": "dummy"}, clear=False),
                    mock.patch.object(sts, "get_client", return_value=FakeClient()),
                    mock.patch.object(sts, "sync_tab_rows", side_effect=fake_sync_tab),
                    mock.patch.object(sts, "sync_market_mood_row"),
                    mock.patch.object(sts, "ensure_weekly_audit_row"),
                    mock.patch.object(sts, "ensure_monthly_audit_row"),
                    mock.patch.object(sts, "ensure_quarterly_audit_row"),
                ):
                    sts.main()
            finally:
                os.chdir(old_cwd)

        rows = captured["Stock_Mentions"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0],
            [
                "2026-12-25",
                "BEL",
                "@ZeeBusiness",
                "Buy",
                "400",
                "Order win",
                "High Signal (fundamental catalyst)",
                "Anil Singhvi",
                "Indian Equity",
            ],
        )
        self.assertEqual(
            rows[1],
            [
                "2026-12-25",
                "Nifty 50",
                "@ETNow",
                "Watch",
                "25,500",
                "Index wrap",
                "Low Signal (intraday / anchor mention)",
                "N/A",
                "",
            ],
        )


class TestRssExpansionAndChannels(unittest.TestCase):
    def test_etnow_swadesh_in_channels(self):
        self.assertIn("@ETNowSwadesh", fnd.CHANNEL_HANDLES)

    def test_rss_feeds_include_live_sources_and_skip_dead_domains(self):
        expected_sources = {
            "ET Markets",
            "ET Stocks",
            "ET Results",
            "ET IPO",
            "LiveMint Markets",
            "LiveMint Companies",
            "BS Markets",
            "BS Companies",
            "CNBC-TV18 Market",
            "CNBC-TV18 Business",
            "Hindu BL Markets",
            "Hindu BL Companies",
        }
        self.assertTrue(expected_sources.issubset(set(fnd.RSS_FEEDS.keys())))
        blocked_or_stale = (
            "moneycontrol.com",
            "financialexpress.com",
            "ndtvprofit.com",
            "zeebiz.com",
            "bloombergquint",
        )
        for name, url in fnd.RSS_FEEDS.items():
            for bad in blocked_or_stale:
                self.assertNotIn(bad, url.lower(), f"{name} unexpectedly uses {bad}")

    def test_fetch_rss_feed_sends_user_agent_and_timeout(self):
        captured = {}

        class FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"<rss/>"

        def fake_urlopen(req, timeout=None):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["timeout"] = timeout
            return FakeResp()

        with (
            mock.patch.object(fnd.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(fnd.feedparser, "parse", return_value=types.SimpleNamespace(entries=[])),
        ):
            _, status = fnd.fetch_rss_feed("https://example.com/rss.xml", timeout=12)

        self.assertEqual(status, 200)
        self.assertEqual(captured["timeout"], 12)
        self.assertIn("mozilla/5.0", captured["headers"].get("user-agent", "").lower())
        self.assertIn("application/rss+xml", captured["headers"].get("accept", "").lower())

    def test_fetch_todays_rss_isolates_http_errors_filters_ist_and_dedups(self):
        import datetime as _dt
        import urllib.error as _uerr

        target_day = _dt.date(2026, 12, 25)
        fake_feeds = {
            "Bad Feed": "https://example.com/bad.rss",
            "Feed A": "https://example.com/a.rss",
            "Feed B": "https://example.com/b.rss",
        }
        parsed_a = types.SimpleNamespace(
            entries=[
                {
                    "title": "Stock A jumps",
                    "link": "https://example.com/story-1?utm_source=rss",
                    "published": "Fri, 25 Dec 2026 09:30:00 +0530",
                    "summary": "Summary A",
                },
                {
                    "title": "Old UTC-yesterday IST-today check",
                    "link": "https://example.com/story-2",
                    # 2026-12-24 20:00 UTC == 2026-12-25 01:30 IST (should KEEP)
                    "published": "Thu, 24 Dec 2026 20:00:00 +0000",
                    "summary": "Overnight IST story",
                },
                {
                    "title": "Yesterday IST story",
                    "link": "https://example.com/story-old",
                    # 2026-12-24 18:00 UTC == 2026-12-24 23:30 IST (should SKIP)
                    "published": "Thu, 24 Dec 2026 18:00:00 +0000",
                    "summary": "Old summary",
                },
            ]
        )
        parsed_b = types.SimpleNamespace(
            entries=[
                {
                    "title": "Stock A jumps (dup)",
                    "link": "https://example.com/story-1?utm_medium=feed",
                    "published": "Fri, 25 Dec 2026 10:00:00 +0530",
                    "summary": "Dup summary",
                },
                {
                    "title": "Stock B rallies",
                    "link": "https://example.com/story-3",
                    "published": "Fri, 25 Dec 2026 11:00:00 +0530",
                    "summary": "Summary B",
                },
            ]
        )

        def fake_fetch(url):
            if url.endswith("bad.rss"):
                raise _uerr.HTTPError(url, 403, "Forbidden", None, None)
            if url.endswith("a.rss"):
                return parsed_a, 200
            return parsed_b, 200

        class FakeSoup:
            def __init__(self, text, parser):
                self._text = text

            def get_text(self, sep=" ", strip=True):
                return self._text.strip() if strip else self._text

        with (
            mock.patch.object(fnd, "RSS_FEEDS", fake_feeds),
            mock.patch.object(fnd, "TODAY_IST", target_day),
            mock.patch.object(fnd, "fetch_rss_feed", side_effect=fake_fetch),
            mock.patch.object(fnd, "BeautifulSoup", FakeSoup),
        ):
            articles = fnd.fetch_todays_rss_articles()

        self.assertEqual(len(articles), 3)
        self.assertEqual(
            [a["title"] for a in articles],
            ["Stock A jumps", "Old UTC-yesterday IST-today check", "Stock B rallies"],
        )


if __name__ == "__main__":
    unittest.main()
