from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import re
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
        self.assertIn("Bayer", body.decode("utf-8"))
        status, _, _, body = self.request("GET", "/search?q=Martin+Wolf")
        self.assertEqual(status, 200)
        self.assertIn("Martin Wolf", body.decode("utf-8"))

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
        self.assertEqual((st["stories"], st["candidates"], st["by_model"], st["ready"]), (9, 187, True, True))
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

            # 9) Gzip works on Atom, JSON Feed, and JSON API too
            for p in ("/feed.xml", "/feed.json", "/api/status.json"):
                status, _, hg, bg = self.request("GET", p, headers={"Accept-Encoding": "gzip"}, conn=conn)
                self.assertEqual((status, hg.get("Content-Encoding")), (200, "gzip"), p)
                self.assertGreater(len(gzip.decompress(bg)), 0, p)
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
        for path in ("/", "/archive", "/search?q=Energy", "/topics", "/topic/energy", "/missing-page"):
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
