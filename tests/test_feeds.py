import gzip
import io
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from brief import config, feeds
from brief.config import Source
from tests.helpers import ATOM, RSS

FT = Source("FT", (("world", "https://ft.example/world"), ("markets", "https://ft.example/markets")), "paywalled",
            "https://ft.example/ft-edit", "FT Edit")
TECH = Source("Tech Daily", (("all", "https://tech.example/feed"),))

# The FT Edit feed: the first item of RSS only, with the FT's tracking query.
EDIT = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>FT Edit</title>
<item><title>Ministers agree &#8216;a deal&#8217; on grain</title>
<link>https://www.ft.com/content/11111111-1111-1111-1111-111111111111?syn-25a6b1a6=1</link>
<description>The accord covers shipping through the Black Sea</description>
<pubDate>Sat, 21 Nov 2026 18:07:02 GMT</pubDate></item>
</channel></rss>"""


def downloader(fail: tuple[str, ...] = ()):
    def download(url):
        if any(f in url for f in fail):
            raise OSError("timed out")
        return {"https://ft.example/ft-edit": EDIT, "https://tech.example/feed": ATOM}.get(url, RSS)
    return download


class ParseTest(unittest.TestCase):
    def test_reads_items_and_skips_ones_without_a_date(self):
        items = feeds.parse_feed(RSS, "world")
        self.assertEqual(len(items), 2)
        a = items[0]
        self.assertEqual(a.id, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(a.url, "https://www.ft.com/content/11111111-1111-1111-1111-111111111111")
        self.assertEqual(a.title, "Ministers agree ‘a deal’ on grain")
        self.assertEqual(a.standfirst, "The accord covers shipping through the Black Sea")
        self.assertEqual(a.published, datetime(2026, 11, 21, 18, 7, 2, tzinfo=timezone.utc))

    def test_reads_atom_and_cleans_other_outlets_links(self):
        items = feeds.parse_feed(ATOM, "all", "Tech Daily")
        self.assertEqual(len(items), 1)  # the entry with no link is left out
        a = items[0]
        self.assertEqual((a.id, a.url), ("https://tech.example/2026/11/21/merge",) * 2)
        self.assertEqual((a.title, a.standfirst, a.source), ("Chip maker & rival merge", "The deal is worth $5bn", "Tech Daily"))
        self.assertEqual(a.published, datetime(2026, 11, 21, 22, 30, tzinfo=timezone.utc))  # published, not updated

    def test_merge_keeps_one_per_id_with_every_section(self):
        merged = feeds.merge(feeds.parse_feed(RSS, "world") + feeds.parse_feed(RSS, "markets"))
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0].sections, ["world", "markets"])

    def test_window_is_open_at_the_start_closed_at_the_end(self):
        items = feeds.parse_feed(RSS, "world")
        start = datetime(2026, 11, 21, 5, 0, tzinfo=timezone.utc)
        end = datetime(2026, 11, 21, 18, 7, 2, tzinfo=timezone.utc)
        self.assertEqual([a.title for a in feeds.in_window(items, start, end)], ["Ministers agree ‘a deal’ on grain"])

    def test_user_agent_is_derived_from_version_file(self):
        version = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        self.assertIn(f"news-brief/{version}", feeds.USER_AGENT)
        self.assertNotIn("news-brief/0.3 ", feeds.USER_AGENT)

    def test_clean_strips_double_escaped_html_tags(self):
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Test</title>
        <item><title>Double &amp;lt;b&amp;gt;escaped&amp;lt;/b&amp;gt; title</title>
        <link>https://news.example/story/1</link>
        <description>&amp;lt;p&amp;gt;First &amp;lt;em&amp;gt;line&amp;lt;/em&amp;gt; &amp;amp;amp; second.&amp;lt;/p&amp;gt;</description>
        <pubDate>Sat, 21 Nov 2026 18:07:02 GMT</pubDate></item>
        </channel></rss>"""
        (a,) = feeds.parse_feed(xml, "world", "News")
        self.assertEqual(a.title, "Double escaped title")
        self.assertEqual(a.standfirst, "First line & second.")
        self.assertNotIn("<p>", a.standfirst)
        self.assertEqual(feeds._clean("1 &lt; 2 and 3 &gt; 1"), "1 < 2 and 3 > 1")

    def test_article_id_strips_only_tracking_params_and_keeps_cms_ids(self):
        kept_uid, kept_url = feeds.article_id(
            "https://cms.example/article?p=123&utm_source=rss&fbclid=xyz&gclid=1&syn-abc=1&at_medium=RSS&ocid=ms&ref=home&mc_cid=9#top"
        )
        self.assertEqual((kept_uid, kept_url), ("https://cms.example/article?p=123",) * 2)
        multi_uid, multi_url = feeds.article_id("https://cms.example/read?id=456&page=2&utm_campaign=daily")
        self.assertEqual((multi_uid, multi_url), ("https://cms.example/read?id=456&page=2",) * 2)
        # Non-FT domain ending in "ft.com" must not be rewritten as FT.
        non_ft = "https://notft.com/content/11111111-1111-1111-1111-111111111111?id=456"
        self.assertEqual(feeds.article_id(non_ft), (non_ft, non_ft))

    def test_atom_falls_back_to_content_when_summary_is_missing_or_empty(self):
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>
        <entry><title>No summary</title>
        <link rel="alternate" href="https://blog.example/1?id=10"/>
        <content type="html">&lt;p&gt;Full &lt;b&gt;content&lt;/b&gt; text&lt;/p&gt;</content>
        <published>2026-11-21T12:00:00Z</published></entry>
        <entry><title>Empty summary</title>
        <link rel="alternate" href="https://blog.example/2"/>
        <summary type="html">&lt;br/&gt;   </summary>
        <content type="html">&lt;p&gt;Fallback body&lt;/p&gt;</content>
        <published>2026-11-21T11:00:00Z</published></entry>
        <entry><title>Has summary</title>
        <link rel="alternate" href="https://blog.example/3"/>
        <summary>Short summary</summary>
        <content>Longer content ignored when summary exists</content>
        <published>2026-11-21T10:00:00Z</published></entry>
        </feed>"""
        items = feeds.parse_feed(atom, "all", "Blog")
        by_title = {a.title: a for a in items}
        self.assertEqual(by_title["No summary"].standfirst, "Full content text")
        self.assertEqual(by_title["No summary"].url, "https://blog.example/1?id=10")
        self.assertEqual(by_title["Empty summary"].standfirst, "Fallback body")
        self.assertEqual(by_title["Has summary"].standfirst, "Short summary")

    def test_merge_preserves_richer_standfirst_across_feeds(self):
        t = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
        short = feeds.Article("id-1", "https://news.example/1", "Title", "Brief.", t, ["world"], "News", feeds.FREE)
        rich = feeds.Article("id-1", "https://news.example/1", "Title", "Much fuller standfirst with details.", t, ["markets"], "News", feeds.FREE)
        (m1,) = feeds.merge([short, rich])
        self.assertEqual(m1.standfirst, "Much fuller standfirst with details.")
        self.assertEqual(m1.sections, ["world", "markets"])
        (m2,) = feeds.merge([rich, short])
        self.assertEqual(m2.standfirst, "Much fuller standfirst with details.")
        self.assertEqual(m2.sections, ["markets", "world"])

    def test_parse_feed_rejects_unsafe_link_schemes_and_empty_netloc(self):
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Mixed</title>
        <item><title>JS</title><link>javascript:alert(1)</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        <item><title>Data</title><link>data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        <item><title>File</title><link>file:///etc/passwd</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        <item><title>NoHost</title><link>https:///only-a-path</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        <item><title>Relative</title><link>/news/123</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        <item><title>Valid</title><link>https://news.example/ok</link><pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item>
        </channel></rss>"""
        self.assertEqual([a.title for a in feeds.parse_feed(rss, "all", "Mixed")], ["Valid"])

        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><title>Mixed</title>
        <entry><title>JS</title><link href="javascript:alert(1)"/><published>2026-11-21T18:00:00Z</published></entry>
        <entry><title>Good</title><link href="http://news.example/ok"/><published>2026-11-21T18:00:00Z</published></entry>
        </feed>"""
        self.assertEqual([a.title for a in feeds.parse_feed(atom, "all", "Mixed")], ["Good"])


class FetchTest(unittest.TestCase):
    def test_marks_ft_edit_items_unlocked_the_other_ft_items_paywalled_and_free_outlets_free(self):
        articles, errors = feeds.fetch([FT, TECH], downloader())
        self.assertEqual(errors, [])
        by_title = {a.title: a for a in articles}
        edit = by_title["Ministers agree ‘a deal’ on grain"]
        self.assertEqual((edit.source, edit.access, edit.via, edit.readable), ("FT", "unlocked", "FT Edit", True))
        self.assertEqual(edit.sections, ["world", "markets", "FT Edit"])
        self.assertEqual(edit.url, "https://www.ft.com/content/11111111-1111-1111-1111-111111111111")
        shut = by_title["Central bank holds rates"]
        self.assertEqual((shut.access, shut.via, shut.readable), ("paywalled", "", False))
        self.assertEqual((by_title["Chip maker & rival merge"].source, by_title["Chip maker & rival merge"].access), ("Tech Daily", "free"))

    def test_without_the_ft_edit_feed_every_ft_item_counts_as_paywalled(self):
        articles, errors = feeds.fetch([FT], downloader(fail=("ft-edit",)))
        self.assertEqual(errors, ["FT FT Edit: timed out"])
        self.assertEqual({a.access for a in articles}, {"paywalled"})

    def test_fetch_survives_a_failing_feed(self):
        articles, errors = feeds.fetch([FT, TECH], downloader(fail=("markets", "tech.example")))
        self.assertEqual(len(articles), 2)
        self.assertEqual(errors, ["FT markets: timed out", "Tech Daily all: timed out"])

    def test_items_carry_source_and_access_through_pending(self):
        articles, _ = feeds.fetch([FT], downloader())
        a = articles[0]
        self.assertEqual(feeds.Article.from_dict(a.to_dict()), a)
        old = {k: v for k, v in a.to_dict().items() if k not in {"source", "access", "via"}}  # a 0.2.0 item
        self.assertEqual((feeds.Article.from_dict(old).source, feeds.Article.from_dict(old).access), ("FT", "paywalled"))


class SourcesTest(unittest.TestCase):
    def test_the_shipped_sources_load_with_ft_edit_for_the_ft(self):
        sources = config.load({"DATA_DIR": "/tmp"}).sources
        ft = next(s for s in sources if s.name == "FT")
        self.assertEqual((ft.access, ft.unlocked, ft.unlocked_label), ("paywalled", "https://www.ft.com/ft-edit?format=rss", "FT Edit"))
        self.assertGreaterEqual(len(sources), 5)
        self.assertTrue(all(s.access == "free" for s in sources if s.name != "FT"))
        names = {s.name for s in sources}
        self.assertLessEqual({"The Conversation", "VoxEU", "ProPublica", "Rest of World"}, names)  # analysis and opinion
        guardian = dict(next(s for s in sources if s.name == "Guardian").feeds)
        self.assertIn("opinion", guardian)
        self.assertTrue(all(url.startswith("https://") for s in sources for _, url in s.feeds))

    def test_sources_file_is_checked(self):
        cases = {
            '[[source]]\nname = "X"\naccess = "free"\n': "has no feeds",
            '[[source]]\nname = "X"\naccess = "metered"\n[source.feeds]\na = "https://x.example/rss"\n': "access must be",
            '[[source]]\nname = "X"\n[source.feeds]\na = "ftp://x.example/rss"\n': "must be a feed URL",
            '[[source]]\nname = "X"\nunlocked = "https://x.example/u"\n[source.feeds]\na = "https://x.example/rss"\n': "only for a paywalled",
            "": "lists no sources",
            "[[source": "can't read",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.toml"
            for text, expect in cases.items():
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load({"DATA_DIR": tmp, "SOURCES_FILE": str(path)})
                self.assertIn(expect, str(ctx.exception))
            path.write_text('[[source]]\nname = "X"\n[source.feeds]\nall = "https://x.example/rss"\n', encoding="utf-8")
            (only,) = config.load({"DATA_DIR": tmp, "SOURCES_FILE": str(path)}).sources
            self.assertEqual((only.name, only.access, only.feeds), ("X", "free", (("all", "https://x.example/rss"),)))


def _serve(handler_cls):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class DownloadAndSecurityTest(unittest.TestCase):
    def test_gzip_and_deflate_decompression_and_request_headers(self):
        seen_headers = []
        raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_deflate_bytes = raw_deflate.compress(RSS) + raw_deflate.flush()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                seen_headers.append((self.path, dict(self.headers)))
                if self.path == "/gzip":
                    body = gzip.compress(RSS)
                    enc = "gzip"
                elif self.path == "/deflate":
                    body = zlib.compress(RSS)
                    enc = "deflate"
                else:
                    body = raw_deflate_bytes
                    enc = "deflate"
                self.send_response(200)
                self.send_header("Content-Encoding", enc)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd, base = _serve(Handler)
        try:
            with mock.patch("brief.feeds._check_url"):
                for path in ("/gzip", "/deflate", "/raw-deflate"):
                    self.assertEqual(feeds._download(base + path), RSS)
            for _, hdrs in seen_headers:
                self.assertEqual(hdrs.get("User-Agent"), feeds.USER_AGENT)
                self.assertIn("gzip", hdrs.get("Accept-Encoding", ""))
                self.assertIn("deflate", hdrs.get("Accept-Encoding", ""))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_size_cap_rejects_oversized_wire_and_decompressed_bodies(self):
        bomb = gzip.compress(b"x" * 4096)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if self.path == "/cl":
                    body = b"a" * 2000
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/stream":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"b" * 2000)
                elif self.path == "/bomb":
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(bomb)))
                    self.end_headers()
                    self.wfile.write(bomb)

        httpd, base = _serve(Handler)
        try:
            with mock.patch("brief.feeds._check_url"):
                for path in ("/cl", "/stream", "/bomb"):
                    with self.subTest(path=path):
                        with self.assertRaises(ValueError) as ctx:
                            feeds._download(base + path, max_bytes=1024, retries=0)
                        self.assertIn("exceeds 1024 bytes", str(ctx.exception))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_ssrf_blocks_private_loopback_link_local_multicast_reserved_and_cgnat(self):
        blocked_urls = [
            "http://127.0.0.1/feed",
            "http://[::1]/feed",
            "http://10.0.0.1/feed",
            "http://172.16.5.1/feed",
            "http://192.168.1.10/feed",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/feed",         # Tailscale CGNAT start
            "http://100.127.255.254/feed",    # Tailscale CGNAT end
            "http://224.0.0.1/feed",          # multicast
            "http://240.0.0.1/feed",          # reserved
            "http://0.0.0.0/feed",            # unspecified
            "http://[fc00::1]/feed",          # IPv6 ULA
            "http://[fe80::1]/feed",          # IPv6 link-local
            "http://[::ffff:127.0.0.1]/feed", # IPv4-mapped loopback
            "http://[::ffff:100.64.1.2]/feed",
            "file:///etc/passwd",
            "ftp://example.com/feed.xml",
        ]
        for url in blocked_urls:
            with self.subTest(url=url):
                with self.assertRaises(feeds.SSRFError):
                    feeds._check_url(url)

        # DNS resolving to private / CGNAT or mixed public + private IPs is blocked and never retried.
        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.10.20", 443)),
        ]
        with (
            mock.patch("brief.feeds.socket.getaddrinfo", return_value=fake_infos) as m_dns,
            mock.patch("brief.feeds.time.sleep") as m_sleep,
        ):
            with self.assertRaises(feeds.SSRFError):
                feeds._download("https://evil.example/feed.xml", retries=2)
            self.assertEqual(m_dns.call_count, 1)
            m_sleep.assert_not_called()

        # Public address passes cleanly.
        pub_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch("brief.feeds.socket.getaddrinfo", return_value=pub_info):
            feeds._check_url("https://public.example/feed.xml")

    def test_ssrf_blocks_redirects_to_private_or_cgnat_targets(self):
        targets = {
            "/to-meta": (302, "http://169.254.169.254/latest/meta-data/"),
            "/to-cgnat": (307, "http://100.64.0.42/secret"),
            "/to-file": (302, "file:///etc/passwd"),
            "/to-ftp": (301, "ftp://example.com/feed.xml"),
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                code, dest = targets[self.path]
                self.send_response(code)
                self.send_header("Location", dest)
                self.end_headers()

        httpd, base = _serve(Handler)
        real_check = feeds._check_url

        def allow_only_local_origin(url: str) -> None:
            if url.startswith(base + "/"):
                return
            real_check(url)

        try:
            with mock.patch("brief.feeds._check_url", side_effect=allow_only_local_origin):
                for path in targets:
                    with self.subTest(path=path):
                        with self.assertRaises(feeds.SSRFError):
                            feeds._download(base + path, retries=1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_download_retries_transient_errors_and_not_permanent_4xx(self):
        attempts = {"flaky": 0, "missing": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if self.path == "/flaky":
                    attempts["flaky"] += 1
                    if attempts["flaky"] < 3:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(RSS)))
                    self.end_headers()
                    self.wfile.write(RSS)
                else:
                    attempts["missing"] += 1
                    self.send_response(404)
                    self.end_headers()

        httpd, base = _serve(Handler)
        try:
            with (
                mock.patch("brief.feeds._check_url"),
                mock.patch("brief.feeds.time.sleep") as m_sleep,
            ):
                body = feeds._download(base + "/flaky", retries=2)
                self.assertEqual(body, RSS)
                self.assertEqual(attempts["flaky"], 3)
                self.assertEqual(m_sleep.call_count, 2)

                m_sleep.reset_mock()
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    feeds._download(base + "/missing", retries=2)
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()
                self.assertEqual(attempts["missing"], 1)
                m_sleep.assert_not_called()
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Connection reset / timeout also retries and recovers when the next attempt succeeds.
        calls = 0

        class FakeResp:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, n=-1):
                if getattr(self, "_done", False):
                    return b""
                self._done = True
                return RSS

        def flaky_open(req, timeout=20):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionResetError("reset by peer")
            if calls == 2:
                raise TimeoutError("timed out")
            return FakeResp()

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = flaky_open
        with (
            mock.patch("brief.feeds._check_url"),
            mock.patch("brief.feeds.urllib.request.build_opener", return_value=fake_opener),
            mock.patch("brief.feeds.time.sleep") as m_sleep,
        ):
            self.assertEqual(feeds._download("https://ft.example/ft-edit", retries=2), RSS)
            self.assertEqual(calls, 3)
            self.assertEqual(m_sleep.call_count, 2)

    def test_interleave_and_per_host_concurrency_cap(self):
        big_ft = Source(
            "FT",
            tuple((f"s{i}", f"https://www.ft.com/s{i}") for i in range(6)),
            "paywalled",
            "https://www.ft.com/ft-edit",
            "FT Edit",
        )
        bbc = Source("BBC", (("world", "https://feeds.bbci.co.uk/world"), ("biz", "https://feeds.bbci.co.uk/biz")))
        jobs = [(s, sec, url) for s in (big_ft, bbc) for sec, url in s.feeds]
        jobs += [(big_ft, big_ft.unlocked_label, big_ft.unlocked)]
        order = [jobs[i] for i in feeds._interleave_jobs(jobs)]
        # Interleaved round-robin across outlets, with FT Edit prioritised first for FT.
        self.assertEqual([(s.name, sec) for s, sec, _ in order[:4]], [
            ("FT", "FT Edit"), ("BBC", "world"), ("FT", "s0"), ("BBC", "biz"),
        ])

        lock = threading.Lock()
        active: dict[str, int] = {}
        peak: dict[str, int] = {}

        def slow_download(url: str) -> bytes:
            host = url.split("/")[2]
            with lock:
                active[host] = active.get(host, 0) + 1
                peak[host] = max(peak.get(host, 0), active[host])
            try:
                time.sleep(0.03)
                return EDIT if "ft-edit" in url else RSS
            finally:
                with lock:
                    active[host] -= 1

        articles, errors = feeds.fetch([big_ft, bbc], download=slow_download)
        self.assertEqual(errors, [])
        self.assertTrue(articles)
        self.assertLessEqual(peak["www.ft.com"], feeds.MAX_PER_HOST)

    def test_conditional_get_304_cache_hit_update_and_corrupt_recovery(self):
        state = {"version": 1, "requests": []}
        updated_rss = RSS.replace(b"Central bank holds rates", b"Central bank cuts rates")
        last_mod = "Sat, 21 Nov 2026 19:00:00 GMT"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                inm = self.headers.get("If-None-Match")
                ims = self.headers.get("If-Modified-Since")
                state["requests"].append((inm, ims))
                etag = f'"v{state["version"]}"'
                if inm == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                payload = RSS if state["version"] == 1 else updated_rss
                self.send_response(200)
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_mod)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        httpd, base = _serve(Handler)
        try:
            src = Source("CacheNews", (("world", base + "/feed.xml"),))
            with tempfile.TemporaryDirectory() as tmp:
                cache_file = Path(tmp) / "feed-cache.json"
                with mock.patch("brief.feeds._check_url"):
                    # Run 1: cache miss -> 200 OK, persisted to disk.
                    a1, e1 = feeds.fetch([src], cache_path=cache_file)
                    self.assertEqual(e1, [])
                    self.assertTrue(cache_file.exists())
                    self.assertEqual(state["requests"][0], (None, None))
                    self.assertIn("Central bank holds rates", {a.title for a in a1})

                    # Run 2: reloads cache from disk, sends validators, server replies 304 -> cached items returned.
                    a2, e2 = feeds.fetch([src], cache_path=cache_file)
                    self.assertEqual(e2, [])
                    self.assertEqual(state["requests"][1], ('"v1"', last_mod))
                    self.assertEqual([a.title for a in a2], [a.title for a in a1])

                    # Run 3: server updates ETag -> 200 OK with fresh body.
                    state["version"] = 2
                    a3, e3 = feeds.fetch([src], cache_path=cache_file)
                    self.assertEqual(e3, [])
                    self.assertEqual(state["requests"][2], ('"v1"', last_mod))
                    self.assertIn("Central bank cuts rates", {a.title for a in a3})

                    # Corrupt cache file on disk must not break fetching.
                    cache_file.write_text("{not valid json", encoding="utf-8")
                    a4, e4 = feeds.fetch([src], cache_path=cache_file)
                    self.assertEqual(e4, [])
                    self.assertIn("Central bank cuts rates", {a.title for a in a4})
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_parse_feed_blocks_dtd_and_entity_expansion(self):
        billion_laughs = b"""<?xml version="1.0"?>
        <!DOCTYPE lolz [
          <!ENTITY lol "lol">
          <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
        ]>
        <rss version="2.0"><channel><item><title>&lol2;</title>
        <link>https://evil.example/1</link>
        <pubDate>Sat, 21 Nov 2026 18:00:00 GMT</pubDate></item></channel></rss>"""
        with self.assertRaises(ValueError) as ctx:
            feeds.parse_feed(billion_laughs, "world", "Evil")
        self.assertIn("DTD", str(ctx.exception))

        src = Source("Evil", (("world", "https://evil.example/rss"),))
        articles, errors = feeds.fetch([src], download=lambda _: billion_laughs)
        self.assertEqual(articles, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("DTD", errors[0])

    def test_check_url_returns_ips_blocks_nat64_and_invalid_ports(self):
        pub_info = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0)),
        ]
        with mock.patch("brief.feeds.socket.getaddrinfo", return_value=pub_info):
            ips = feeds._check_url("https://public.example/feed.xml")
        self.assertEqual(ips, ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"))
        self.assertEqual(feeds._check_url("http://93.184.216.34/feed.xml"), ("93.184.216.34",))

        for bad in (
            "http://[64:ff9b::127.0.0.1]/feed",
            "http://[64:ff9b::10.0.0.1]/feed",
            "http://public.example:99999/feed",
            "http://public.example:notaport/feed",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(feeds.SSRFError):
                    feeds._check_url(bad)

    def test_download_pins_validated_ip_and_ignores_env_proxies(self):
        seen_hosts = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                seen_hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.send_header("Content-Length", str(len(RSS)))
                self.end_headers()
                self.wfile.write(RSS)

        httpd, base = _serve(Handler)
        port = httpd.server_address[1]
        try:
            url = f"http://rebind.invalid:{port}/feed.xml"
            with (
                mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}),
                mock.patch("brief.feeds._check_url", return_value=("127.0.0.1",)),
            ):
                body = feeds._download(url, retries=0)
            self.assertEqual(body, RSS)
            self.assertEqual(seen_hosts, [f"rebind.invalid:{port}"])
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Verify HTTPS pins TCP connect to resolved IP while keeping original hostname for TLS SNI.
        fake_sock = mock.Mock()
        fake_ctx = mock.Mock()
        fake_ctx.wrap_socket.return_value = mock.Mock()
        conn = feeds._PinnedHTTPSConnection("secure.example", 443, context=fake_ctx, pinned_ips=("93.184.216.34",))
        with mock.patch("brief.feeds.socket.create_connection", return_value=fake_sock) as m_conn:
            conn.connect()
        m_conn.assert_called_once_with(("93.184.216.34", 443), conn.timeout, None)
        fake_ctx.wrap_socket.assert_called_once_with(fake_sock, server_hostname="secure.example")

    def test_feed_cache_evicts_on_validatorless_200_prunes_and_fsyncs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed-cache.json"
            c = feeds.FeedCache(path)
            c.update("https://a.example/rss", RSS, etag='"v1"', last_modified="Sat, 21 Nov 2026 18:00:00 GMT")
            c.update("https://stale.example/rss", RSS, etag='"old"')
            with mock.patch("brief.feeds.os.fsync") as m_fsync:
                c.save()
            self.assertEqual(m_fsync.call_count, 1)

            # 200 OK with neither ETag nor Last-Modified evicts stale validators.
            c.update("https://a.example/rss", RSS, None, None)
            self.assertEqual(c.headers_for("https://a.example/rss"), {})
            self.assertIsNone(c.body_for("https://a.example/rss"))

            # Pruning removes inactive feed URLs on save.
            c.update("https://keep.example/rss", RSS, etag='"k1"')
            c.save(active_urls={"https://keep.example/rss"})

            reloaded = feeds.FeedCache(path)
            self.assertEqual(reloaded.headers_for("https://keep.example/rss"), {"If-None-Match": '"k1"'})
            self.assertEqual(reloaded.headers_for("https://stale.example/rss"), {})
            self.assertEqual(reloaded.headers_for("https://a.example/rss"), {})

    def test_read_limited_enforces_monotonic_transfer_deadline(self):
        ticks = iter([100.0, 100.5, 131.0])

        class SlowResp:
            headers = {}

            def read(self, n=-1):
                return b"x" * 16

        with mock.patch("brief.feeds.time.monotonic", side_effect=lambda: next(ticks)):
            with self.assertRaises(TimeoutError):
                feeds._read_limited(SlowResp(), max_bytes=1024, timeout=30.0)

    def test_semaphore_released_during_retry_backoff(self):
        sem = threading.Semaphore(1)
        acquired_during_sleep = []

        def fake_sleep(_delay):
            got = sem.acquire(blocking=False)
            acquired_during_sleep.append(got)
            if got:
                sem.release()

        attempts = 0

        class FakeResp:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, n=-1):
                if getattr(self, "_done", False):
                    return b""
                self._done = True
                return RSS

        def flaky_open(req, timeout=20):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b""))
            return FakeResp()

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = flaky_open
        with (
            mock.patch("brief.feeds._check_url", return_value=("93.184.216.34",)),
            mock.patch("brief.feeds.urllib.request.build_opener", return_value=fake_opener),
            mock.patch("brief.feeds.time.sleep", side_effect=fake_sleep),
        ):
            body = feeds._download("https://ft.example/rss", retries=1, semaphore=sem)
        self.assertEqual(body, RSS)
        self.assertEqual(acquired_during_sleep, [True])

    def test_http_error_closed_and_ssl_cert_error_not_retried(self):
        fp = mock.Mock()
        err = urllib.error.HTTPError("https://x.example/rss", 404, "Not Found", {}, fp)
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = err
        with (
            mock.patch("brief.feeds._check_url", return_value=("93.184.216.34",)),
            mock.patch("brief.feeds.urllib.request.build_opener", return_value=fake_opener),
        ):
            with self.assertRaises(urllib.error.HTTPError):
                feeds._download("https://x.example/rss", retries=1)
        fp.close.assert_called()

        ssl_err = ssl.SSLCertVerificationError(1, "cert verify failed")
        self.assertFalse(feeds._is_transient(ssl_err))
        self.assertFalse(feeds._is_transient(urllib.error.URLError(ssl_err)))
        fake_opener.open.reset_mock()
        fake_opener.open.side_effect = urllib.error.URLError(ssl_err)
        with (
            mock.patch("brief.feeds._check_url", return_value=("93.184.216.34",)),
            mock.patch("brief.feeds.urllib.request.build_opener", return_value=fake_opener),
            mock.patch("brief.feeds.time.sleep") as m_sleep,
        ):
            with self.assertRaises(urllib.error.URLError):
                feeds._download("https://x.example/rss", retries=2)
        self.assertEqual(fake_opener.open.call_count, 1)
        m_sleep.assert_not_called()

    def test_date_parses_lowercase_z_and_european_tz_abbreviations(self):
        self.assertEqual(feeds._date("2026-11-21T18:00:00z"), datetime(2026, 11, 21, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(feeds._date("Sat, 21 Nov 2026 18:00:00 CET"), datetime(2026, 11, 21, 17, 0, tzinfo=timezone.utc))
        self.assertEqual(feeds._date("Sun, 21 Jun 2026 18:00:00 CEST"), datetime(2026, 6, 21, 16, 0, tzinfo=timezone.utc))
        self.assertEqual(feeds._date("Sun, 21 Jun 2026 18:00:00 BST"), datetime(2026, 6, 21, 17, 0, tzinfo=timezone.utc))
        self.assertEqual(feeds._date("Sat, 21 Nov 2026 18:00:00 WET"), datetime(2026, 11, 21, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(feeds._date("Sun, 21 Jun 2026 18:00:00 WEST"), datetime(2026, 6, 21, 17, 0, tzinfo=timezone.utc))

    def test_clean_strips_script_style_comments_and_attr_gt(self):
        raw = "<style>body{color:red}</style><script>alert(1 < 2)</script><!-- secret --><a title='a > b'>Visible</a> text"
        self.assertEqual(feeds._clean(raw), "Visible text")
        self.assertEqual(feeds._clean("&lt;script&gt;evil()&lt;/script&gt;Safe"), "Safe")

    def test_uuid_case_insensitive_host_norm_merge_readable_and_empty_unlocked_warning(self):
        uid, url = feeds.article_id("HTTPS://WWW.FT.COM/content/11111111-AAAA-BBBB-CCCC-111111111111")
        self.assertEqual(uid, "11111111-aaaa-bbbb-cccc-111111111111")
        self.assertEqual(url, "https://www.ft.com/content/11111111-aaaa-bbbb-cccc-111111111111")

        n_uid, n_url = feeds.article_id("HTTPS://News.Example:8443/Path/Case?id=1&utm_source=x")
        self.assertEqual((n_uid, n_url), ("https://news.example:8443/Path/Case?id=1",) * 2)

        t = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
        paywalled = feeds.Article("id-1", "https://pay.example/1", "Title", "Short", t, ["world"], "Pay", feeds.PAYWALLED)
        readable = feeds.Article("id-1", "https://free.example/1", "Title", "Longer desc", t, ["top"], "Free", feeds.FREE)
        (m1,) = feeds.merge([paywalled, readable])
        self.assertTrue(m1.readable)
        self.assertEqual((m1.access, m1.source, m1.url), (feeds.FREE, "Free", "https://free.example/1"))
        (m2,) = feeds.merge([readable, paywalled])
        self.assertTrue(m2.readable)

        empty_rss = b'<?xml version="1.0"?><rss version="2.0"><channel><title>FT Edit</title></channel></rss>'
        with self.assertLogs("brief.feeds", level="WARNING") as cm:
            feeds.fetch([FT], download=lambda u: empty_rss if "ft-edit" in u else RSS)
        self.assertTrue(any("0 items" in msg for msg in cm.output))

    def test_read_limited_cuts_off_real_slow_loris_tcp_server(self):
        stop_srv = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve_trickle():
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.settimeout(2.0)
                    conn.recv(4096)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10000\r\nConnection: close\r\n\r\n")
                    for _ in range(40):
                        if stop_srv.is_set():
                            break
                        try:
                            conn.sendall(b"x")
                        except OSError:
                            break
                        stop_srv.wait(0.15)
            except OSError:
                pass

        t = threading.Thread(target=serve_trickle, daemon=True)
        t.start()
        try:
            import urllib.request

            t0 = time.monotonic()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=5.0) as resp:
                with self.assertRaises(TimeoutError):
                    feeds._read_limited(resp, max_bytes=10000, timeout=0.35)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
        finally:
            stop_srv.set()
            srv.close()
            t.join(timeout=2.0)

    def test_feed_cache_handles_invalid_utf8_and_keeps_dirty_on_save_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed-cache.json"
            path.write_bytes(b"\xff\xfe\x00not-utf8")
            with self.assertLogs("brief.feeds", level="WARNING"):
                c = feeds.FeedCache(path)
            self.assertEqual(c.headers_for("https://a.example/rss"), {})

            c.update("https://a.example/rss", RSS, etag='"v1"')
            with mock.patch("brief.feeds.os.replace", side_effect=OSError("disk full")):
                with self.assertLogs("brief.feeds", level="WARNING"):
                    c.save()
            # _dirty must stay True after a failed save so the next save writes the data.
            self.assertTrue(c._dirty)
            c.save()
            self.assertFalse(c._dirty)
            self.assertEqual(feeds.FeedCache(path).headers_for("https://a.example/rss"), {"If-None-Match": '"v1"'})

    def test_safe_xml_sets_external_entity_ref_handler(self):
        real_create = feeds.xml_expat.ParserCreate
        created = []

        def spy_create(*args, **kwargs):
            p = real_create(*args, **kwargs)
            created.append(p)
            return p

        with mock.patch.object(feeds.xml_expat, "ParserCreate", side_effect=spy_create):
            feeds.parse_feed(RSS, "world")
        self.assertEqual(len(created), 1)
        self.assertIs(created[0].ExternalEntityRefHandler, feeds._forbid_xml_dtd)

    def test_connect_pinned_fails_over_across_multiple_ips(self):
        fake_sock = mock.Mock()
        tried = []

        def fake_create(addr, timeout, source_address):
            tried.append(addr)
            if addr[0] == "203.0.113.1":
                raise OSError("network unreachable")
            return fake_sock

        with mock.patch("brief.feeds.socket.create_connection", side_effect=fake_create):
            got = feeds._connect_pinned(("203.0.113.1", "203.0.113.2"), 443, 5.0, None)
        self.assertIs(got, fake_sock)
        self.assertEqual(tried, [("203.0.113.1", 443), ("203.0.113.2", 443)])

    def test_multi_hop_redirect_pins_each_hop_and_clears_redirect_cache(self):
        hop2_hosts = []

        class Hop2(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                hop2_hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.send_header("Content-Length", str(len(RSS)))
                self.end_headers()
                self.wfile.write(RSS)

        httpd2, _ = _serve(Hop2)
        port2 = httpd2.server_address[1]

        class Hop1(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://hop2.invalid:{port2}/final")
                self.end_headers()

        httpd1, _ = _serve(Hop1)
        port1 = httpd1.server_address[1]
        try:
            checked = []

            def fake_check(url):
                checked.append(url)
                return ("127.0.0.1",)

            with mock.patch("brief.feeds._check_url", side_effect=fake_check):
                body = feeds._download(f"http://hop1.invalid:{port1}/start", retries=0)
            self.assertEqual(body, RSS)
            self.assertEqual(hop2_hosts, [f"hop2.invalid:{port2}"])
            self.assertEqual(checked, [f"http://hop1.invalid:{port1}/start", f"http://hop2.invalid:{port2}/final"])

            # Verify _SafeRedirectHandler clears _checked_redirect after consuming it.
            handler = feeds._SafeRedirectHandler()
            req = mock.Mock(full_url="http://hop1.invalid/start", timeout=10)
            req.get_method.return_value = "GET"
            req.headers = {}
            req.unredirected_hdrs = {}
            req.origin_req_host = "hop1.invalid"
            fp = mock.Mock()
            with mock.patch("brief.feeds._check_url", return_value=("93.184.216.34",)):
                handler._checked_redirect = ("http://hop2.invalid/final", ("93.184.216.34",))
                handler.redirect_request(req, fp, 302, "Found", {}, "http://hop2.invalid/final")
            self.assertIsNone(handler._checked_redirect)
        finally:
            httpd1.shutdown()
            httpd1.server_close()
            httpd2.shutdown()
            httpd2.server_close()

    def test_download_uses_fresh_request_object_on_each_retry(self):
        seen_reqs = []

        class FakeResp:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self, n=-1):
                if getattr(self, "_done", False):
                    return b""
                self._done = True
                return RSS

        def flaky_open(req, timeout=20):
            seen_reqs.append(req)
            if len(seen_reqs) == 1:
                req.redirect_dict = {"http://stale.example/": 5}
                raise ConnectionResetError("reset")
            return FakeResp()

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = flaky_open
        with (
            mock.patch("brief.feeds._check_url", return_value=("93.184.216.34",)),
            mock.patch("brief.feeds.urllib.request.build_opener", return_value=fake_opener),
            mock.patch("brief.feeds.time.sleep"),
        ):
            self.assertEqual(feeds._download("https://ft.example/rss", retries=1), RSS)
        self.assertEqual(len(seen_reqs), 2)
        self.assertIsNot(seen_reqs[0], seen_reqs[1])
        self.assertFalse(hasattr(seen_reqs[1], "redirect_dict"))


if __name__ == "__main__":
    unittest.main()
