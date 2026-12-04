"""Cross-PR integration tests for news_brief v0.6.0.

Verifies unified HTML/CSS/CSP invariants across all routes (with BRIEF_TWEAKS=0 and 1),
footer navigation parity, canonical Markdown parity across export/API/CLI, canonical URL/ID
matching between render._save_btn() and SavedStore, removal of Wave 1 shims, opt-in TTS_AUTO
best-effort synthesis, and v0.6.0 release metadata consistency.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import audio, export, external, job, saved, server, weekly
from brief.model import Brief, Read, Story
from brief.saved import SavedStore
from brief.store import Store

from .helpers import art, cfg

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Europe/Amsterdam")
SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.DOTALL | re.IGNORECASE)
STYLE_RE = re.compile(r"<style\b", re.IGNORECASE)
INLINE_HANDLER_RE = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)


def _seed_full_site(store: Store, saved_store: SavedStore) -> Brief:
    b1 = Brief(
        date="2026-11-21",
        issued="2026-11-21T07:00:00+01:00",
        window_start="2026-11-20T07:00:00+01:00",
        window_end="2026-11-21T07:00:00+01:00",
        candidates=20,
        stories=[
            Story(
                id="s-prev",
                url="https://www.bbc.co.uk/news/world-prev",
                headline="Previous day lead",
                summary="Summary from the previous day.",
                weight=4,
                topics=["Energy", "EU"],
                place="Brussels",
                published="2026-11-21T05:00:00+01:00",
                source="BBC",
                access="free",
            )
        ],
        lines=[],
        reads=[],
        writer="claude",
    )
    b2 = Brief(
        date="2026-11-22",
        issued="2026-11-22T07:00:00+01:00",
        window_start="2026-11-21T07:00:00+01:00",
        window_end="2026-11-22T07:00:00+01:00",
        candidates=30,
        stories=[
            Story(
                id="https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                url="https://WWW.FT.COM:443/content/11111111-1111-1111-1111-111111111111?utm_source=rss&utm_medium=feed#top",
                headline="European grid pact backed by capitals",
                summary="Energy ministers agreed on cross-border interconnectors.",
                weight=5,
                topics=["Energy", "EU"],
                place="Brussels",
                published="2026-11-22T06:00:00+01:00",
                source="FT",
                access="unlocked",
                via="FT Edit",
            ),
            Story(
                id="s-2",
                url="https://www.theguardian.com/business/2026/nov/22/markets-calm?fbclid=abc123",
                headline="Markets steady after central bank guidance",
                summary="Investors digested inflation figures across Europe.",
                weight=3,
                topics=["Markets"],
                place="London",
                published="2026-11-22T05:30:00+01:00",
                source="Guardian",
                access="free",
            ),
        ],
        lines=[],
        reads=[
            Read(
                id="https://www.theguardian.com/long-read/grid",
                url="https://www.theguardian.com/long-read/grid?utm_campaign=weekend#sec1",
                headline="Inside Europe's power grid overhaul",
                note="Deep dive into transmission lines.",
                published="2026-11-22T04:00:00+01:00",
                source="Guardian",
                access="free",
            )
        ],
        writer="claude",
    )
    store.save(b1)
    store.save(b2)
    saved_store.add({
        "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
        "headline": "European grid pact backed by capitals",
        "source": "FT",
        "via": "FT Edit",
        "brief_date": "2026-11-22",
        "kind": "story",
        "topics": ["Energy", "EU"],
    })
    return b2


class _IntegrationServerBase(unittest.TestCase):
    tweaks = "0"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(
            self.tmp.name,
            HOST="127.0.0.1",
            PORT="0",
            BRIEF_MODE="external",
            BRIEF_URL="https://brief.example.ts.net",
            BRIEF_TWEAKS=self.tweaks,
        )
        self.store = Store(self.cfg.data_dir)
        self.saved_store = SavedStore(self.cfg.data_dir)
        self.latest_brief = _seed_full_site(self.store, self.saved_store)
        self.httpd = server.serve(self.cfg, self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, method: str, path: str, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def _assert_all_html_routes_invariants(self):
        # All HTML routes, including empty weekly and 404
        routes = [
            ("/", 200, "/"),
            ("/2026-11-22", 200, "/"),
            ("/2026-11-21", 200, ""),
            ("/archive", 200, "/archive"),
            ("/search", 200, "/search"),
            ("/search?q=grid", 200, "/search"),
            ("/topics", 200, "/topics"),
            ("/topic/energy", 200, ""),
            ("/saved", 200, "/saved"),
            ("/weekly", 200, "/weekly"),
            ("/weekly/2026-W47", 200, "/weekly"),
            ("/does-not-exist", 404, ""),
        ]
        nav_targets = ("/archive", "/weekly", "/topics", "/search", "/saved", "/feed.xml", "/podcast.xml")

        for path, expected_status, current in routes:
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, expected_status, f"{path} (tweaks={self.tweaks})")
            html = body.decode("utf-8")
            _, body_html = html.split("</head>", 1)

            # 1. Zero <style> tags inside <body> even with BRIEF_TWEAKS=1
            self.assertIsNone(
                STYLE_RE.search(body_html),
                f"<style> leaked into <body> on {path} (tweaks={self.tweaks})",
            )

            # 2. Strict SHA-256 CSP matches every inline <script> and zero inline event handlers
            csp = headers["Content-Security-Policy"]
            m = re.search(r"script-src\s+([^;]+)", csp)
            self.assertIsNotNone(m, f"missing script-src on {path}")
            script_src = m.group(1)
            self.assertNotIn("'unsafe-inline'", script_src, path)
            scripts = SCRIPT_RE.findall(html)
            self.assertGreaterEqual(len(scripts), 2, path)
            for script_body in scripts:
                digest = base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
                self.assertIn(f"'sha256-{digest}'", script_src, f"unhashed <script> on {path} (tweaks={self.tweaks})")
            # Strip <script> bodies before checking for inline on*= HTML attributes
            html_no_scripts = SCRIPT_RE.sub("", html)
            self.assertIsNone(INLINE_HANDLER_RE.search(html_no_scripts), f"inline on*= attribute found on {path}")

            # 3. Unified footer navigation parity across all HTML routes
            self.assertIn('<nav aria-label="Brief navigation">', body_html, path)
            footer_html = body_html[body_html.rfind('<footer class="foot">') :]
            for target in nav_targets:
                if target == current:
                    self.assertNotIn(f'href="{target}"', footer_html, f"{path} should omit self link {target}")
                else:
                    self.assertIn(f'href="{target}"', footer_html, f"{path} missing footer link {target}")
            if current != "/":
                self.assertIn('href="/"', footer_html, f"{path} missing Latest brief footer link")


class IntegrationHtmlCspDefaultTest(_IntegrationServerBase):
    tweaks = "0"

    def test_all_html_routes_no_body_style_strict_csp_and_footer_nav(self):
        self._assert_all_html_routes_invariants()

    def test_empty_weekly_and_empty_saved_have_no_body_style_and_unified_footer(self):
        empty_weekly = weekly.render_empty_weekly(tweaks=True)
        _, body_w = empty_weekly.split("</head>", 1)
        self.assertIsNone(STYLE_RE.search(body_w))
        self.assertIn('<nav aria-label="Brief navigation">', body_w)
        self.assertIn('href="/saved"', body_w)
        self.assertIn('href="/podcast.xml"', body_w)

        empty_saved = saved.saved_page([], tweaks=True)
        _, body_s = empty_saved.split("</head>", 1)
        self.assertIsNone(STYLE_RE.search(body_s))
        self.assertIn('<nav aria-label="Brief navigation">', body_s)
        self.assertIn('href="/weekly"', body_s)
        self.assertIn('href="/podcast.xml"', body_s)

    def test_canonical_markdown_parity_export_api_and_cli(self):
        expected = export.format_brief_markdown(self.latest_brief, self.cfg.tz, self.cfg.brief_url)

        status, headers, body = self.request("GET", "/api/brief/2026-11-22.md")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/markdown; charset=utf-8")
        self.assertEqual(body.decode("utf-8"), expected)

        out, err = io.StringIO(), io.StringIO()
        env = {
            "DATA_DIR": str(self.cfg.data_dir),
            "TZ": "Europe/Amsterdam",
            "BRIEF_URL": self.cfg.brief_url,
            "NTFY_URL": "",
        }
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["export", "--date", "2026-11-22", "--markdown"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(out.getvalue(), expected)

    def test_save_btn_canonical_url_and_id_match_saved_store(self):
        status, _, body = self.request("GET", "/2026-11-22")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")

        _, _, api_body = self.request("GET", "/api/saved?status=active")
        saved_items = json.loads(api_body)["items"]
        self.assertEqual(len(saved_items), 1)
        stored = saved_items[0]
        expected_url = "https://www.ft.com/content/11111111-1111-1111-1111-111111111111"
        expected_id = saved.canonical_id(expected_url)
        self.assertEqual(stored["url"], expected_url)
        self.assertEqual(stored["id"], expected_id)

        # The rendered save button must emit canonical URL and canonical ID so SAVE_JS matches stored item
        self.assertIn(f'data-url="{expected_url}"', html)
        self.assertIn(f'data-id="{expected_id}"', html)
        # Safe IDs like "s-2" are preserved while tracking query params on URL are canonicalised
        self.assertIn('data-id="s-2"', html)
        self.assertIn('data-url="https://www.theguardian.com/business/2026/nov/22/markets-calm"', html)
        # URL-shaped read IDs and tracking params on For later reads are also canonicalised
        read_url = "https://www.theguardian.com/long-read/grid"
        self.assertIn(f'data-url="{read_url}"', html)
        self.assertIn(f'data-id="{saved.canonical_id(read_url)}"', html)


class IntegrationHtmlCspTweaksTest(_IntegrationServerBase):
    tweaks = "1"

    def test_all_html_routes_no_body_style_strict_csp_and_footer_nav_with_tweaks(self):
        self._assert_all_html_routes_invariants()
        # Verify tweaks CSS moved to <head> while <details class="tw"> stays in <body>
        _, _, body = self.request("GET", "/")
        html = body.decode("utf-8")
        head, body_html = html.split("</head>", 1)
        self.assertIn(".tw {", head)
        self.assertIn('<details class="tw" id="tw" open>', body_html)


class Wave1ShimRemovalAndReleaseMetadataTest(unittest.TestCase):
    def test_wave1_shims_removed(self):
        self.assertFalse(hasattr(weekly, "with_footer_link"))
        self.assertFalse(hasattr(external, "_clear_pending_if_matching"))
        self.assertFalse(hasattr(server, "_format_brief_markdown"))

    def test_version_and_compose_tag_match_0_6_0(self):
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(version, "0.6.0")
        compose_path = ROOT / "deploy" / "compose.yaml"
        if compose_path.exists():
            compose = compose_path.read_text(encoding="utf-8")
            self.assertIn("image: ghcr.io/gonnzalofr/news-brief:0.6.0", compose)
        changelog_path = ROOT / "CHANGELOG.md"
        if changelog_path.exists():
            changelog = changelog_path.read_text(encoding="utf-8")
            self.assertIn("## 0.6.0", changelog)


class TtsAutoHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.brief = Brief(
            date="2026-11-22",
            issued="2026-11-22T07:00:00+01:00",
            window_start="2026-11-21T07:00:00+01:00",
            window_end="2026-11-22T07:00:00+01:00",
            candidates=10,
            stories=[
                Story(
                    id="s-1",
                    url="https://www.bbc.co.uk/news/world-1",
                    headline="Lead headline",
                    summary="Summary text.",
                    weight=4,
                    topics=["Markets"],
                    place="London",
                    published="2026-11-22T06:00:00+01:00",
                    source="BBC",
                    access="free",
                )
            ],
            lines=[],
            reads=[],
            writer="claude",
        )
        self.now = datetime(2026, 11, 22, 7, 0, tzinfo=TZ)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tts_auto_disabled_by_default_does_not_call_generate_audio(self):
        c = cfg(self.tmp.name, TTS_URL="https://tts.example/v1/audio/speech", TTS_AUTO="0")
        with mock.patch.object(audio, "generate_audio") as mock_gen:
            pushed = job.publish(c, self.store, self.brief, push=False, now=self.now)
        self.assertFalse(pushed)
        mock_gen.assert_not_called()

    def test_tts_auto_enabled_triggers_generate_audio_on_non_empty_brief(self):
        c = cfg(self.tmp.name, TTS_URL="https://tts.example/v1/audio/speech", TTS_AUTO="1")
        with mock.patch.object(audio, "generate_audio") as mock_gen:
            job.publish(c, self.store, self.brief, push=False, now=self.now)
        mock_gen.assert_called_once_with(self.brief, c)

    def test_tts_auto_skipped_for_empty_brief_or_missing_tts_url(self):
        empty_brief = Brief(
            date="2026-11-22",
            issued="2026-11-22T07:00:00+01:00",
            window_start="2026-11-21T07:00:00+01:00",
            window_end="2026-11-22T07:00:00+01:00",
            candidates=0,
            stories=[],
            lines=[],
            reads=[],
            writer="",
        )
        c_enabled = cfg(self.tmp.name, TTS_URL="https://tts.example/v1/audio/speech", TTS_AUTO="1")
        c_no_url = cfg(self.tmp.name, TTS_URL="", TTS_AUTO="1")
        with mock.patch.object(audio, "generate_audio") as mock_gen:
            job.publish(c_enabled, self.store, empty_brief, push=False, now=self.now)
            job.publish(c_no_url, self.store, self.brief, push=False, now=self.now)
        mock_gen.assert_not_called()

    def test_tts_auto_failure_is_non_fatal_and_scrubs_secrets(self):
        c = cfg(
            self.tmp.name,
            TTS_URL="https://user:super-tts-pass@tts.example/v1/audio/speech?key=secret-query-99",
            TTS_API_KEY="tts-secret-token-xyz",
            TTS_AUTO="1",
        )
        sent: list[str] = []

        def fake_send(url, token, title, body, **kw):
            sent.append(title)
            return True

        err_msg = (
            "TTS failed for https://user:super-tts-pass@tts.example/v1/audio/speech?key=secret-query-99 "
            "with Bearer tts-secret-token-xyz"
        )
        with (
            mock.patch.object(audio, "generate_audio", side_effect=audio.AudioError(err_msg)),
            self.assertLogs("brief.job", level="ERROR") as logs,
        ):
            pushed = job.publish(c, self.store, self.brief, push=True, send=fake_send, now=self.now)
        self.assertTrue(pushed)
        self.assertEqual(len(sent), 1)
        self.assertIsNotNone(self.store.load("2026-11-22"))
        self.assertEqual(self.store.state().get("last_success"), self.brief.issued)
        joined = "\n".join(logs.output)
        self.assertNotIn("tts-secret-token-xyz", joined)
        self.assertNotIn("secret-query-99", joined)
        self.assertNotIn("super-tts-pass", joined)

    def test_tts_auto_also_runs_via_external_ingest(self):
        c = cfg(self.tmp.name, BRIEF_MODE="external", TTS_URL="https://tts.example/v1/audio/speech", TTS_AUTO="1")
        arts = [art(1, "Lead headline", hour=5, day=22, source="BBC", access="free")]
        out = external.fetch(c, self.store, now=self.now, push=False, fetch=lambda _s: (arts, []))
        answer = {
            "stories": [{
                "id": arts[0].id,
                "source": "BBC",
                "headline": "Lead headline",
                "summary": "Summary text.",
                "weight": 4,
                "topics": ["Markets"],
                "place": "London",
                "also": [],
            }],
            "lines": [],
            "reads": [],
        }
        with mock.patch.object(audio, "generate_audio") as mock_gen:
            brief, _ = external.ingest(c, self.store, json.dumps(answer), writer="claude", push=False, now=self.now, fetch_id=out["fetch_id"])
        mock_gen.assert_called_once_with(brief, c)


if __name__ == "__main__":
    unittest.main()
