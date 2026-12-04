from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import re
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from brief import render, server
from brief.model import Brief, Line, Read, Story, iso
from brief.store import Store
from tests.helpers import cfg

TZ = ZoneInfo("Europe/Amsterdam")
SAMPLE_PATH = Path(__file__).resolve().parent.parent / "samples" / "sample-brief.json"
ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}
SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def _sample_brief(day: str = "2026-11-22") -> Brief:
    data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    data["date"] = day
    data["issued"] = f"{day}T07:00:00+01:00"
    return Brief.from_dict(data)


def _brief(day: str, headline: str, summary: str, topics: list[str], writer: str = "claude-opus-5-5 (Claude)") -> Brief:
    return Brief(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=42,
        stories=[
            Story(
                id=f"id-{day}",
                url=f"https://news.example/{day}/lead",
                headline=headline,
                summary=summary,
                weight=5,
                topics=topics,
                place="London",
                published=f"{day}T05:30:00+00:00",
                also=[],
                source="BBC",
                access="free",
                via="",
            )
        ],
        lines=[Line(f"l-{day}", f"https://news.example/{day}/line", "Central bank signals pause.", f"{day}T04:00:00+00:00", source="Guardian", access="free")],
        reads=[Read(f"r-{day}", f"https://news.example/{day}/read", "Weekend essay on grids", "Long read note.", f"{day}T03:00:00+00:00", source="FT", access="unlocked", via="FT Edit")],
        writer=writer,
        failures=[],
    )


class _ServerBase(unittest.TestCase):
    tweaks = "0"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(
            self.tmp.name,
            HOST="127.0.0.1",
            PORT="0",
            BRIEF_MODE="external",
            BRIEF_URL="https://brief.example",
            BRIEF_TWEAKS=self.tweaks,
        )
        self.store = Store(self.cfg.data_dir)
        self.httpd = server.serve(self.cfg, self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, method: str, path: str, headers: dict[str, str] | None = None, conn: http.client.HTTPConnection | None = None):
        own = conn is None
        c = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.request(method, path, headers=headers or {})
            resp = c.getresponse()
            body = resp.read()
            return resp.status, resp.version, dict(resp.getheaders()), body
        finally:
            if own:
                c.close()


class ServerRoutesAndHardeningTest(_ServerBase):
    def _seed(self):
        self.store.save(_brief("2026-11-21", "Talks <b>stall</b> in Geneva", "Negotiators paused talks.", ["Energy", "US markets"]))
        self.store.save(_sample_brief("2026-11-22"))
        self.store.set_state(
            last_success=iso(datetime.now(TZ) - timedelta(hours=1)),
            last_attempt=iso(datetime.now(TZ) - timedelta(hours=1)),
            last_error="",
            last_writer="claude-opus-5-5 (Claude)",
            unlocked_seen=["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"],
        )

    def test_protocol_version_and_socket_timeout(self):
        handler = server.make_handler(self.cfg, self.store)
        self.assertEqual(handler.protocol_version, "HTTP/1.1")
        self.assertEqual(handler.timeout, 15)

    def test_home_archive_and_date_pages(self):
        self._seed()
        status, ver, headers, body = self.request("GET", "/")
        self.assertEqual((status, ver), (200, 11))
        html = body.decode("utf-8")
        self.assertIn("EU raises the prospect", html)
        self.assertIn('href="/2026-11-21"', html)
        self.assertIn("text/html", headers["Content-Type"])

        status, _, _, body = self.request("GET", "/2026-11-21")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", html)
        self.assertIn('href="/2026-11-22"', html)

        status, _, _, body = self.request("GET", "/archive")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('href="/2026-11-22"', html)
        self.assertIn('href="/2026-11-21"', html)

        # Home page uses precomputed dates for neighbours without calling store.dates() redundantly.
        with mock.patch.object(self.store, "dates", side_effect=AssertionError("home should not rescan dates")):
            self.assertEqual(self.request("GET", "/")[0], 200)

    def test_static_assets_are_cached_in_memory(self):
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("static assets should be served from memory")):
            status, _, headers, body = self.request("GET", "/favicon.svg")
            self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))
            self.assertTrue(body.startswith(b"<svg"))
            status, _, headers, body = self.request("GET", "/favicon-32.png")
            self.assertEqual((status, headers["Content-Type"]), (200, "image/png"))
            self.assertTrue(body.startswith(b"\x89PNG"))

    def test_search_page_results_punctuation_and_xss_escaping(self):
        self._seed()
        # Empty search page
        status, _, _, body = self.request("GET", "/search")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('action="/search"', html)
        self.assertIn('href="/topic/energy"', html)

        # Story search
        status, _, _, body = self.request("GET", "/search?q=Nvidia")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("Nvidia faces an SEC probe", html)
        self.assertIn('href="/2026-11-22#s4"', html)

        # Line & Read search
        status, _, _, body = self.request("GET", "/search?q=Bayer")
        self.assertEqual(status, 200)
        bayer_html = body.decode("utf-8")
        self.assertNotIn("No results", bayer_html)
        self.assertIn("Bayer", bayer_html)
        status, _, _, body = self.request("GET", "/search?q=ProPublica")
        self.assertEqual(status, 200)
        pp_html = body.decode("utf-8")
        self.assertNotIn("No results", pp_html)
        self.assertIn("Who pays when private water utilities run dry", pp_html)

        # Tricky FTS5 punctuation never 500s
        status, _, _, body = self.request("GET", "/search?q=NOT+%28foo%3Abar%29*+---+%22unclosed")
        self.assertEqual(status, 200)
        self.assertIn("No results", body.decode("utf-8"))

        # Model text & query text are HTML-escaped
        status, _, _, body = self.request("GET", "/search?q=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

        status, _, _, body = self.request("GET", "/search?q=Geneva")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", html)
        self.assertNotIn("<b>stall</b>", html)

    def test_topics_and_topic_timeline_pages(self):
        self._seed()
        status, _, _, body = self.request("GET", "/topics")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('href="/topic/energy"', html)
        self.assertIn('href="/topic/us-markets"', html)
        self.assertIn("3 stories", html)  # 2 in sample + 1 in 2026-11-21

        status, _, _, body = self.request("GET", "/topic/us-markets")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("US tech stocks plunge", html)
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", html)
        self.assertLess(html.index("US tech stocks plunge"), html.index("Talks &lt;b&gt;stall&lt;/b&gt;"))

        # Unknown topic and nested slash -> lightweight 404
        self.assertEqual(self.request("GET", "/topic/does-not-exist")[0], 404)
        self.assertEqual(self.request("GET", "/topic/a/b")[0], 404)

    def test_atom_xml_and_json_feed_empty_and_populated(self):
        # Empty feeds are still valid Atom 1.0 & JSON Feed 1.1
        status, _, headers, body = self.request("GET", "/feed.xml")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/atom+xml; charset=utf-8")
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "{http://www.w3.org/2005/Atom}feed")
        self.assertEqual(root.findall("a:entry", ATOM_NS), [])

        status, _, headers, body = self.request("GET", "/feed.json")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/feed+json; charset=utf-8")
        jfeed = json.loads(body)
        self.assertEqual(jfeed["version"], "https://jsonfeed.org/version/1.1")
        self.assertEqual(jfeed["items"], [])

        # Populated feeds
        self._seed()
        status, _, _, body = self.request("GET", "/feed.xml")
        self.assertEqual(status, 200)
        root = ET.fromstring(body)
        entries = root.findall("a:entry", ATOM_NS)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].findtext("a:id", namespaces=ATOM_NS), "https://brief.example/2026-11-22")
        self.assertIn("22 Nov", entries[0].findtext("a:title", namespaces=ATOM_NS))
        self.assertEqual(entries[1].findtext("a:id", namespaces=ATOM_NS), "https://brief.example/2026-11-21")
        # Escaped HTML in content
        content_21 = entries[1].findtext("a:content", namespaces=ATOM_NS)
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", content_21)
        self.assertNotIn("<b>stall</b>", content_21)
        cats = [c.attrib["term"] for c in entries[1].findall("a:category", ATOM_NS)]
        self.assertEqual(cats, ["energy", "us-markets"])

        status, _, _, body = self.request("GET", "/feed.json")
        self.assertEqual(status, 200)
        jfeed = json.loads(body)
        self.assertEqual(jfeed["home_page_url"], "https://brief.example/")
        self.assertEqual(jfeed["feed_url"], "https://brief.example/feed.json")
        self.assertEqual([i["url"] for i in jfeed["items"]], ["https://brief.example/2026-11-22", "https://brief.example/2026-11-21"])
        self.assertIn("EU raises the prospect", jfeed["items"][0]["content_text"])
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", jfeed["items"][1]["content_html"])

    def test_api_brief_by_date_and_status_widget(self):
        # Before any brief: /api/status.json still returns 200 compact summary with ready=False
        status, _, headers, body = self.request("GET", "/api/status.json")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        st = json.loads(body)
        self.assertEqual(set(st), {"date", "lead", "stories", "candidates", "by_model", "age_hours", "ready"})
        self.assertEqual((st["date"], st["stories"], st["ready"]), (None, 0, False))

        self._seed()
        status, _, headers, body = self.request("GET", "/api/status.json")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        st = json.loads(body)
        self.assertEqual(st["date"], "2026-11-22")
        self.assertEqual(st["lead"], "EU raises the prospect of ‘no deal’ at COP31")
        self.assertEqual((st["stories"], st["candidates"], st["by_model"], st["ready"]), (9, 312, True, True))
        self.assertIsInstance(st["age_hours"], float)

        # Single brief API
        status, _, headers, body = self.request("GET", "/api/brief/2026-11-21.json")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        bjson = json.loads(body)
        self.assertEqual(bjson["date"], "2026-11-21")
        self.assertEqual(bjson["page"], "https://brief.example/2026-11-21")
        self.assertEqual(bjson["lead"]["headline"], "Talks <b>stall</b> in Geneva")

        # Missing & invalid brief dates -> 404 JSON
        for bad in ("/api/brief/2020-01-01.json", "/api/brief/not-a-date.json", "/api/unknown"):
            s, _, h, b = self.request("GET", bad)
            self.assertEqual((s, h["Content-Type"]), (404, "application/json"))
            self.assertIn("error", json.loads(b))

    def test_healthz_is_lean_without_unlocked_seen(self):
        self._seed()
        status, _, headers, body = self.request("GET", "/healthz")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["last_writer"], "claude-opus-5-5 (Claude)")
        self.assertNotIn("unlocked_seen", data)
        self.assertNotIn("11111111-1111-1111-1111-111111111111", body.decode("utf-8"))

    def test_readyz_valid_stale_malformed_naive_degraded_and_pending(self):
        # Empty state -> 503
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertFalse(data["ready"])
        self.assertIsNone(data["age_hours"])
        self.assertIsNone(data["latest_date"])
        self.assertIsNone(data["pending_age_minutes"])

        # Fresh & healthy -> 200
        self._seed()
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ready"])
        self.assertEqual(data["latest_date"], "2026-11-22")
        self.assertTrue(data["by_model"])
        self.assertFalse(data["degraded"])
        self.assertIsNone(data["pending_age_minutes"])
        self.assertGreaterEqual(data["age_hours"], 0.9)
        self.assertLessEqual(data["age_hours"], 1.5)

        # Pending file present -> pending_age_minutes reported
        self.store.save_pending({"version": 2, "brief": {}, "items": []})
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIsInstance(data["pending_age_minutes"], float)
        self.assertGreaterEqual(data["pending_age_minutes"], 0.0)
        self.store.clear_pending()

        # Fallback brief (writer="") -> degraded=True, by_model=False
        self.store.save(_brief("2026-11-23", "Fallback lead", "Summary", ["Energy"], writer=""))
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["by_model"])
        self.assertTrue(data["degraded"])

        # Stale last_success (> 26h) -> 503
        self.store.set_state(last_success=iso(datetime.now(TZ) - timedelta(hours=30)))
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertFalse(data["ready"])
        self.assertGreater(data["age_hours"], 26.0)

        # Malformed last_success -> 503 (never 500!)
        self.store.set_state(last_success="not-a-timestamp")
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertFalse(data["ready"])
        self.assertIsNone(data["age_hours"])

        # Naive last_success (missing tz offset) -> 503 (never 500!)
        self.store.set_state(last_success="2026-12-03T16:00:00")
        status, _, _, body = self.request("GET", "/readyz")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertFalse(data["ready"])
        self.assertIsNone(data["age_hours"])

    def test_keep_alive_etag_304_gzip_and_head(self):
        self._seed()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            # 1) Plain GET on persistent HTTP/1.1 connection
            status, ver, headers, plain = self.request("GET", "/archive", conn=conn)
            self.assertEqual((status, ver), (200, 11))
            etag = headers.get("ETag")
            self.assertTrue(etag)
            self.assertEqual(headers.get("Vary"), "Accept-Encoding")
            self.assertNotIn("Content-Encoding", headers)

            # 2) Conditional GET -> 304 Not Modified with empty body on same connection
            status, _, h304, body304 = self.request("GET", "/archive", headers={"If-None-Match": etag}, conn=conn)
            self.assertEqual((status, body304), (304, b""))
            self.assertEqual(h304.get("ETag"), etag)

            # 3) Multi-value If-None-Match -> 304
            status, _, _, body304 = self.request("GET", "/archive", headers={"If-None-Match": f'"other", {etag}'}, conn=conn)
            self.assertEqual((status, body304), (304, b""))

            # 4) Gzipped GET -> Content-Encoding: gzip, decompresses identically
            status, _, hgz, gz_body = self.request("GET", "/archive", headers={"Accept-Encoding": "gzip"}, conn=conn)
            self.assertEqual(status, 200)
            self.assertEqual(hgz.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(gz_body), plain)
            self.assertLess(len(gz_body), len(plain))

            # 5) Explicit gzip;q=0 -> uncompressed
            status, _, hno, no_body = self.request("GET", "/archive", headers={"Accept-Encoding": "gzip;q=0, identity"}, conn=conn)
            self.assertEqual(status, 200)
            self.assertNotIn("Content-Encoding", hno)
            self.assertEqual(no_body, plain)

            # 6) Binary PNG static asset is NOT gzipped, cached with ETag + 304
            status, _, hpng, png_body = self.request("GET", "/favicon-32.png", headers={"Accept-Encoding": "gzip"}, conn=conn)
            self.assertEqual(status, 200)
            self.assertNotIn("Content-Encoding", hpng)
            self.assertTrue(png_body.startswith(b"\x89PNG"))
            self.assertIn("max-age=86400", hpng["Cache-Control"])
            status, _, _, b304 = self.request("GET", "/favicon-32.png", headers={"If-None-Match": hpng["ETag"]}, conn=conn)
            self.assertEqual((status, b304), (304, b""))

            # 7) SVG static asset IS gzipped when requested
            status, _, hsvg, svg_gz = self.request("GET", "/favicon.svg", headers={"Accept-Encoding": "gzip"}, conn=conn)
            self.assertEqual((status, hsvg.get("Content-Encoding")), (200, "gzip"))
            self.assertTrue(gzip.decompress(svg_gz).startswith(b"<svg"))

            # 8) HEAD on HTML, feed, JSON, static returns headers + Content-Length, empty body
            for p in ("/", "/archive", "/feed.xml", "/feed.json", "/api/status.json", "/favicon.svg"):
                status, _, hhead, bhead = self.request("HEAD", p, conn=conn)
                self.assertEqual((status, bhead), (200, b""), p)
                self.assertGreater(int(hhead["Content-Length"]), 0, p)

            # 9) Gzip works on Atom, JSON Feed, and larger JSON API responses (>= 256 bytes)
            for p in ("/feed.xml", "/feed.json", "/api/latest.json"):
                status, _, hg, bg = self.request("GET", p, headers={"Accept-Encoding": "gzip"}, conn=conn)
                self.assertEqual((status, hg.get("Content-Encoding")), (200, "gzip"), p)
                self.assertGreater(len(gzip.decompress(bg)), 0, p)

            # 10) Tiny JSON bodies (< 256 bytes) are NOT gzipped
            status, _, htiny, btiny = self.request("GET", "/api/unknown", headers={"Accept-Encoding": "gzip"}, conn=conn)
            self.assertEqual(status, 404)
            self.assertNotIn("Content-Encoding", htiny)
            self.assertEqual(json.loads(btiny), {"error": "not found"})
        finally:
            conn.close()

    def test_404_is_lightweight_and_links_home_and_archive(self):
        self._seed()
        with mock.patch.object(self.store, "archive_entries", side_effect=AssertionError("404 must not scan archive")), \
             mock.patch.object(self.store, "dates", side_effect=AssertionError("404 must not scan dates")):
            for path in ("/does-not-exist", "/2099-01-01", "/wp-login.php"):
                status, _, headers, body = self.request("GET", path)
                self.assertEqual(status, 404, path)
                html = body.decode("utf-8")
                self.assertIn('href="/"', html)
                self.assertIn('href="/archive"', html)
                self.assertIn("Content-Security-Policy", headers)

    def test_corrupt_brief_resilience_across_routes(self):
        self._seed()
        (self.store.briefs / "2026-11-23.json").write_text("{corrupt!", encoding="utf-8")
        with self.assertLogs("brief.store", level="WARNING"):
            for path in ("/", "/archive", "/search?q=Nvidia", "/topics", "/feed.xml", "/feed.json", "/api/status.json"):
                status, _, _, _ = self.request("GET", path)
                self.assertEqual(status, 200, path)
            self.assertEqual(self.request("GET", "/2026-11-23")[0], 404)

    def test_security_headers_and_strict_sha256_csp(self):
        self._seed()
        for path in ("/", "/archive", "/search?q=Energy", "/topics", "/topic/energy", "/saved", "/weekly", "/missing-page"):
            status, _, headers, body = self.request("GET", path)
            self.assertIn(status, (200, 404), path)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertIn("camera=()", headers["Permissions-Policy"])

            csp = headers["Content-Security-Policy"]
            self.assertIn("form-action 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            m = re.search(r"script-src\s+([^;]+)", csp)
            self.assertIsNotNone(m, csp)
            script_src = m.group(1)
            self.assertNotIn("'unsafe-inline'", script_src)

            # Every inline <script> in the rendered HTML must have its exact SHA-256 hash in script-src.
            scripts = SCRIPT_RE.findall(body.decode("utf-8"))
            self.assertGreaterEqual(len(scripts), 2, path)
            for script_body in scripts:
                expected = "'sha256-" + base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii") + "'"
                self.assertIn(expected, script_src, f"missing hash for inline script on {path}")

    def test_dynamic_csp_tracks_render_script_changes(self):
        extra = "<script>console.log('ws1-added-script');</script>"
        expected_hash = "'sha256-" + base64.b64encode(hashlib.sha256(b"console.log('ws1-added-script');").digest()).decode("ascii") + "'"
        with mock.patch.object(render, "WS1_EXTRA_SCRIPT", extra, create=True):
            csp = server.build_csp(tweaks=False)
            self.assertIn(expected_hash, csp)
            self.assertNotIn("script-src 'unsafe-inline'", csp)

    def test_error_boundary_returns_500_without_leaking_traceback(self):
        with mock.patch.object(self.store, "archive_entries", side_effect=RuntimeError("secret-db-boom")):
            with self.assertLogs("brief.server", level="ERROR"):
                status, _, headers, body = self.request("GET", "/archive")
            self.assertEqual(status, 500)
            self.assertIn("text/html", headers["Content-Type"])
            text = body.decode("utf-8")
            self.assertNotIn("Traceback", text)
            self.assertNotIn("secret-db-boom", text)

        with mock.patch.object(self.store, "latest", side_effect=RuntimeError("secret-api-boom")):
            with self.assertLogs("brief.server", level="ERROR"):
                status, _, headers, body = self.request("GET", "/api/latest.json")
            self.assertEqual((status, headers["Content-Type"]), (500, "application/json"))
            self.assertEqual(json.loads(body), {"error": "internal server error"})

    def test_safe_href_and_dead_csp_removed_and_unsafe_urls_blocked(self):
        self.assertFalse(hasattr(server, "_safe_href"))
        self.assertFalse(hasattr(server, "CSP"))

        bad_brief = Brief(
            date="2026-11-25",
            issued="2026-11-25T07:00:00+01:00",
            window_start="2026-11-25T00:00:00+01:00",
            window_end="2026-11-25T07:00:00+01:00",
            candidates=10,
            stories=[
                Story(
                    id="u-1",
                    url="//evil.example/proto-rel",
                    headline="ProtoRel Headline",
                    summary="Protocol relative link test.",
                    weight=5,
                    topics=["Security", "Web"],
                    place="London",
                    published="2026-11-25T05:00:00+00:00",
                    source="BBC",
                    access="free",
                ),
                Story(
                    id="u-2",
                    url="http://[bad",
                    headline="MalformedIPv6 Headline",
                    summary="Malformed IPv6 link test.",
                    weight=4,
                    topics=["Security"],
                    place="Paris",
                    published="2026-11-25T04:00:00+00:00",
                    source="DW",
                    access="free",
                ),
            ],
            lines=[],
            reads=[],
            writer="claude",
            failures=[],
        )
        self.store.save(bad_brief)

        for path in ("/search?q=Headline", "/topic/security"):
            status, _, _, body = self.request("GET", path)
            self.assertEqual(status, 200, path)
            html = body.decode("utf-8")
            self.assertIn("ProtoRel Headline", html)
            self.assertIn("MalformedIPv6 Headline", html)
            self.assertNotIn('href="//evil.example', html)
            self.assertNotIn('href="http://[bad', html)

    def test_hardened_send_error_405_transfer_encoding_and_double_slash_paths(self):
        # 1) Unknown / malformed HTTP method via raw socket -> hardened send_error with security headers & no token reflection
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"TRACE<script> / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        text = raw.decode("utf-8", errors="replace")
        self.assertIn("X-Content-Type-Options: nosniff", text)
        self.assertIn("X-Frame-Options: DENY", text)
        self.assertIn("Referrer-Policy: no-referrer", text)
        self.assertIn("Connection: close", text)
        self.assertNotIn("<script>", text)

        # 2) OPTIONS and PUT -> 405 with Allow header, security headers, Connection: close
        for method in ("OPTIONS", "PUT"):
            status, _, headers, _ = self.request(method, "/")
            self.assertEqual(status, 405, method)
            self.assertIn("GET", headers.get("Allow", ""))
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(headers.get("Connection"), "close")

        status, _, headers, _ = self.request("OPTIONS", "/api/saved")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers.get("Allow", ""))

        # 3) Transfer-Encoding on mutation rejected cleanly with Connection: close
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                b"POST /api/saved HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"\r\n"
                b'10\r\n{"url":"http://a"}\r\n0\r\n\r\n'
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith(("HTTP/1.1 501", "HTTP/1.1 400")), resp_text[:120])
        self.assertIn("Connection: close", resp_text)

        # 4) Leading // path -> 404
        status, _, _, _ = self.request("GET", "//evil.example/path")
        self.assertEqual(status, 404)

    def test_keep_alive_framing_on_get_head_and_mutation_errors(self):
        # 1) GET with Transfer-Encoding: chunked -> 501 + security headers + Connection: close
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                b"GET /healthz HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"\r\n"
                b"0\r\n\r\n"
                b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith("HTTP/1.1 501"), resp_text[:120])
        self.assertIn("X-Content-Type-Options: nosniff", resp_text)
        self.assertIn("Connection: close", resp_text)
        self.assertEqual(resp_text.count("HTTP/1.1 "), 1)

        # 2) GET with non-zero Content-Length -> Connection: close (body not parsed as next request)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            body = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            sock.sendall(
                f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith("HTTP/1.1 200"), resp_text[:120])
        self.assertIn("Connection: close", resp_text)
        self.assertEqual(resp_text.count("HTTP/1.1 "), 1)

        # 3) DELETE /api/saved with body -> 405 + Allow + Connection: close (body not parsed as next request)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            smuggled = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            sock.sendall(
                b"DELETE /api/saved HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith("HTTP/1.1 405"), resp_text[:120])
        self.assertIn("Allow:", resp_text)
        self.assertIn("Connection: close", resp_text)
        self.assertEqual(resp_text.count("HTTP/1.1 "), 1)

        # 3b) POST /api/saved/foo with body -> 404 or 405 + Connection: close (body not parsed as next request)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            smuggled = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            sock.sendall(
                b"POST /api/saved/foo HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith(("HTTP/1.1 404", "HTTP/1.1 405")), resp_text[:120])
        self.assertIn("Connection: close", resp_text)
        self.assertEqual(resp_text.count("HTTP/1.1 "), 1)

        # 4) DELETE /api/saved/missing with non-zero Content-Length -> Connection: close
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            smuggled = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            sock.sendall(
                b"DELETE /api/saved/missing HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                + f"Content-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled
            )
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        resp_text = raw.decode("utf-8", errors="replace")
        self.assertTrue(resp_text.startswith("HTTP/1.1 404"), resp_text[:120])
        self.assertIn("Connection: close", resp_text)
        self.assertEqual(resp_text.count("HTTP/1.1 "), 1)

    def test_request_base_url_strict_host_validation_and_origin_reconstruction(self):
        # Configured URL always wins
        self.assertEqual(server._request_base_url({"Host": "ignored.local"}, "https://brief.example"), "https://brief.example")
        # Valid hosts reconstructed cleanly
        self.assertEqual(server._request_base_url({"Host": "Brief.LAN:8080", "X-Forwarded-Proto": "https"}, ""), "https://brief.lan:8080")
        self.assertEqual(server._request_base_url({"Host": "localhost"}, ""), "http://localhost")
        self.assertEqual(server._request_base_url({"Host": "127.0.0.1:8000"}, ""), "http://127.0.0.1:8000")
        self.assertEqual(server._request_base_url({"Host": "[::1]:8080", "X-Forwarded-Proto": "https"}, ""), "https://[::1]:8080")
        self.assertEqual(server._request_base_url({"Host": "[2001:db8::1]"}, ""), "http://[2001:db8::1]")
        # Malformed or adversarial Host headers return ""
        for bad_host in (
            "",
            "   ",
            "evil.example?q=1",
            "evil.example#frag",
            "evil.example:",
            "evil.example:0",
            "evil.example:99999",
            "evil.example:abc",
            'evil.example"<>',
            "evil.example/path",
            "user@evil.example",
            "evil..example",
            "-evil.example",
            "bad_host.example",
            "[not-ipv6]",
            "[::1]:",
            "evil.example\r\nX-Test: 1",
        ):
            self.assertEqual(server._request_base_url({"Host": bad_host}, ""), "", f"should reject {bad_host!r}")

    def test_accessibility_id_content_heading_hierarchy_head_css_nav_and_topic_separators(self):
        self._seed()
        for path in ("/", "/archive", "/search", "/search?q=Nvidia", "/topics", "/topic/energy", "/does-not-exist"):
            status, _, _, body = self.request("GET", path)
            self.assertIn(status, (200, 404), path)
            html = body.decode("utf-8")
            head, body_html = html.split("</head>", 1)
            self.assertIn('id="content"', body_html, path)
            self.assertIn('<nav aria-label="Brief navigation">', body_html, path)
            self.assertNotIn("<style>", body_html, f"unexpected <style> inside <body> on {path}")
            self.assertIn('<link rel="alternate" type="application/atom+xml"', head, path)

        # 500 error page also includes id="content" and unified footer nav
        with mock.patch.object(self.store, "archive_entries", side_effect=RuntimeError("boom")):
            with self.assertLogs("brief.server", level="ERROR"):
                status, _, _, body = self.request("GET", "/archive")
            self.assertEqual(status, 500)
            html500 = body.decode("utf-8")
            self.assertIn('id="content"', html500)
            self.assertIn('<nav aria-label="Brief navigation">', html500)

        # Heading hierarchy: h2 appears before h3 on /search results and /topic/<slug>
        for path in ("/search?q=Nvidia", "/topic/energy"):
            _, _, _, body = self.request("GET", path)
            html = body.decode("utf-8")
            self.assertIn("<h2", html, path)
            self.assertLess(html.index("<h2"), html.index("<h3"), path)

        # Multi-topic links separated by ·
        sep_html = server._topic_links(("Climate", "Energy", "EU"))
        self.assertEqual(sep_html.count('<span class="sep" aria-hidden="true">·</span>'), 2)

        # _EXTRA_CSS accessibility rules
        self.assertNotIn("<style>", server._EXTRA_CSS)
        self.assertNotIn("outline: none", server._EXTRA_CSS)
        self.assertIn("@media print", server._EXTRA_CSS)
        self.assertIn(".search-form", server._EXTRA_CSS.split("@media print", 1)[1])
        # --num-col: 68px is unconditional (before any @media block) and .topics a gets 40px touch height
        before_media = server._EXTRA_CSS.split("@media", 1)[0]
        self.assertIn("--num-col: 68px", before_media)
        self.assertIn(".topics a", server._EXTRA_CSS.split("(pointer: coarse)", 1)[1])

        # Home and archive routes do not call weekly.with_footer_link redundantly
        from brief import weekly as weekly_mod

        with mock.patch.object(weekly_mod, "with_footer_link", side_effect=AssertionError("redundant with_footer_link")):
            self.assertEqual(self.request("GET", "/")[0], 200)
            self.assertEqual(self.request("GET", "/archive")[0], 200)

    def test_svg_csp_bounded_server_audio_etag_cache_and_markdown_api(self):
        self._seed()

        # SVG CSP header on /favicon.svg
        status, _, headers, _ = self.request("GET", "/favicon.svg")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Security-Policy"), "default-src 'none'; style-src 'unsafe-inline'")

        # Bounded concurrency server configuration
        self.assertEqual(self.httpd.request_queue_size, 64)
        self.assertIsInstance(self.httpd._sem, threading.Semaphore)

        # Audio ETag cache avoids repeated hashing across Range requests
        adir = Path(self.tmp.name) / "audio"
        adir.mkdir(parents=True, exist_ok=True)
        audio_bytes = b"ID3" + (b"ABCDEFGH" * 20)
        (adir / "2026-11-22.mp3").write_bytes(audio_bytes)
        from brief import audio as audio_mod

        with mock.patch.object(audio_mod, "stream_etag", wraps=audio_mod.stream_etag) as spy:
            s1, _, h1, _ = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=0-15"})
            s2, _, h2, _ = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=16-31"})
            self.assertEqual((s1, s2), (206, 206))
            self.assertEqual(h1["ETag"], h2["ETag"])
            self.assertEqual(spy.call_count, 1)

        # Sidecar "etag" preferred when valid without calling stream_etag at all
        (adir / "2026-11-21.mp3").write_bytes(audio_bytes)
        (adir / "2026-11-21.json").write_text(
            json.dumps({
                "date": "2026-11-21",
                "format": "mp3",
                "filename": "2026-11-21.mp3",
                "bytes": len(audio_bytes),
                "etag": '"sidecaretag1234567890abcd"',
            }),
            encoding="utf-8",
        )
        with mock.patch.object(audio_mod, "stream_etag", side_effect=AssertionError("should use sidecar etag")):
            s3, _, h3, _ = self.request("GET", "/audio/2026-11-21.mp3", headers={"Range": "bytes=0-7"})
            self.assertEqual(s3, 206)
            self.assertEqual(h3["ETag"], '"sidecaretag1234567890abcd"')

        # Malformed sidecar etags (interior quotes, CRLF, or bool bytes) are rejected and re-hashed
        for idx, (bad_day, bad_meta) in enumerate((
            ("2026-11-18", {"bytes": 1, "etag": '"bad"quote"'}),
            ("2026-11-19", {"bytes": 1, "etag": '"bad\r\nX-Inject: 1"'}),
            ("2026-11-20", {"bytes": True, "etag": '"boolbytesetag"'}),
        )):
            (adir / f"{bad_day}.mp3").write_bytes(b"X")
            (adir / f"{bad_day}.json").write_text(json.dumps(bad_meta), encoding="utf-8")
            with mock.patch.object(audio_mod, "stream_etag", return_value=f'"computed{idx}"') as spy:
                st_b, _, hb, _ = self.request("GET", f"/audio/{bad_day}.mp3")
                self.assertEqual(st_b, 200)
                self.assertEqual(hb["ETag"], f'"computed{idx}"')
                spy.assert_called_once()

        # _method_not_allowed catches BrokenPipeError cleanly
        handler_cls_m = server.make_handler(self.cfg, self.store)
        hm = handler_cls_m.__new__(handler_cls_m)
        hm.path = "/"
        hm.close_connection = False
        hm._send = mock.MagicMock(side_effect=BrokenPipeError("peer reset"))
        hm._method_not_allowed()
        self.assertTrue(hm.close_connection)

        # Truncated audio stream sets close_connection = True so keep-alive never desyncs
        handler_cls = server.make_handler(self.cfg, self.store)
        h = handler_cls.__new__(handler_cls)
        h.command = "GET"
        h.headers = {}
        h.close_connection = False
        h._sent = False
        h.wfile = mock.MagicMock()
        h.send_response = mock.MagicMock()
        h.send_header = mock.MagicMock()
        h.end_headers = mock.MagicMock()

        class _TruncatedFile:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def fileno(self):
                return 0

            def seek(self, _pos):
                return 0

            def read(self, _n):
                return b""  # EOF before expected st_size

        fake_st = mock.Mock(st_size=100, st_mtime_ns=123456)
        with (
            mock.patch("builtins.open", return_value=_TruncatedFile()),
            mock.patch("os.fstat", return_value=fake_st),
            mock.patch.object(audio_mod, "stream_etag", return_value='"truncetag"'),
        ):
            h._send_audio(adir / "2026-11-22.mp3", "audio/mpeg")
        self.assertTrue(h.close_connection)

        # GET /api/brief/<YYYY-MM-DD>.md returns canonical Obsidian Markdown
        status, _, headers, body = self.request("GET", "/api/brief/2026-11-22.md")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/markdown; charset=utf-8")
        md = body.decode("utf-8")
        self.assertTrue(md.startswith("---\n"))
        self.assertIn("# Morning Brief", md)
        self.assertIn("## Stories", md)
        self.assertIn("## Also", md)
        self.assertIn("## For the weekend", md)

        for bad in ("/api/brief/2020-01-01.md", "/api/brief/not-a-date.md"):
            s, _, h, b = self.request("GET", bad)
            self.assertEqual((s, h["Content-Type"]), (404, "application/json"))
            self.assertIn("error", json.loads(b))

    def test_podcast_feed_derives_base_url_from_request_host_when_brief_url_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_url_cfg = cfg(tmp, HOST="127.0.0.1", PORT="0", BRIEF_MODE="external", BRIEF_URL="")
            st = Store(no_url_cfg.data_dir)
            st.save(_sample_brief("2026-11-22"))
            adir = Path(tmp) / "audio"
            adir.mkdir(parents=True, exist_ok=True)
            (adir / "2026-11-22.mp3").write_bytes(b"ID3fake-podcast-bytes")
            httpd = server.serve(no_url_cfg, st)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/podcast.xml", headers={"Host": "brief.lan:8080", "X-Forwarded-Proto": "https"})
                    resp = conn.getresponse()
                    xml_bytes = resp.read()
                    self.assertEqual(resp.status, 200)
                    root = ET.fromstring(xml_bytes)
                    enc = root.find("channel/item/enclosure")
                    self.assertIsNotNone(enc)
                    self.assertEqual(enc.attrib["url"], "https://brief.lan:8080/audio/2026-11-22.mp3")
                finally:
                    conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                t.join(timeout=5)


class ServerTweaksCspTest(_ServerBase):
    tweaks = "1"

    def test_tweaks_enabled_includes_tweaks_script_hash_in_csp(self):
        status, _, headers, body = self.request("GET", "/archive")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        m = re.search(r"script-src\s+([^;]+)", csp)
        self.assertIsNotNone(m)
        script_src = m.group(1)
        self.assertNotIn("'unsafe-inline'", script_src)
        scripts = SCRIPT_RE.findall(body.decode("utf-8"))
        self.assertEqual(len(scripts), 3)  # THEME_EARLY, THEME_SWITCH, TWEAKS
        for script_body in scripts:
            expected = "'sha256-" + base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii") + "'"
            self.assertIn(expected, script_src)


if __name__ == "__main__":
    unittest.main()
