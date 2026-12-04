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
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import saved, server
from brief import store as store_mod
from brief.model import Also, Brief, Line, Read, Story
from brief.saved import SavedItem, SavedStore, ValidationError, canonical_url
from brief.store import Store
from tests.helpers import cfg

TZ = ZoneInfo("Europe/Amsterdam")
SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.DOTALL | re.IGNORECASE)
EXPECTED_SCHEMA_KEYS = {
    "id",
    "url",
    "headline",
    "summary",
    "source",
    "via",
    "brief_date",
    "kind",
    "topics",
    "saved_at",
    "archived",
}


def _sample_brief(day: str = "2026-11-22") -> Brief:
    return Brief(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=42,
        stories=[
            Story(
                id="11111111-1111-1111-1111-111111111111",
                url="https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                headline="EU grid overhaul accelerates",
                summary="Ministers agreed faster permitting for cross-border interconnectors.",
                weight=5,
                topics=["Energy", "EU"],
                place="Brussels",
                published=f"{day}T05:30:00+00:00",
                also=[],
                source="FT",
                access="unlocked",
                via="FT Edit",
            ),
            Story(
                id="https://www.bbc.co.uk/news/world-2",
                url="https://www.bbc.co.uk/news/world-2",
                headline="Central bank holds rates steady",
                summary="Officials signalled patience as services inflation cools.",
                weight=3,
                topics=["US markets"],
                place="London",
                published=f"{day}T04:15:00+00:00",
                also=[],
                source="BBC",
                access="free",
                via="",
            ),
        ],
        lines=[
            Line(
                "l-1",
                "https://www.dw.com/en/line-1",
                "Ports report smoother autumn traffic.",
                f"{day}T03:00:00+00:00",
                source="DW",
                access="free",
            )
        ],
        reads=[
            Read(
                "r-1",
                "https://www.theguardian.com/long-read/grid-history",
                "Inside Europe’s high-voltage backbone",
                "A deep look at subsea cables.",
                f"{day}T02:00:00+00:00",
                source="Guardian",
                access="free",
            )
        ],
        writer="claude-opus-5-5 (Claude)",
        failures=[],
    )


class SavedStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SavedStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_list_archive_unarchive_and_remove_schema(self):
        item, created = self.store.add({
            "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111?utm_source=rss#top",
            "headline": "EU grid overhaul accelerates",
            "summary": "Faster permitting across borders.",
            "source": "FT",
            "via": "FT Edit",
            "brief_date": "2026-11-22",
            "kind": "story",
            "topics": ["Energy", "EU", "energy"],
        })
        self.assertTrue(created)
        data = item.to_dict()
        self.assertEqual(set(data), EXPECTED_SCHEMA_KEYS)
        self.assertEqual(data["url"], "https://www.ft.com/content/11111111-1111-1111-1111-111111111111")
        self.assertEqual(data["topics"], ["Energy", "EU"])
        self.assertFalse(data["archived"])
        self.assertEqual(len(self.store.list("active")), 1)
        self.assertEqual(len(self.store.list("archived")), 0)

        # Deduplication by canonical URL (different tracking query & uppercase scheme/host)
        updated, created2 = self.store.add({
            "url": "HTTPS://WWW.FT.COM/content/11111111-1111-1111-1111-111111111111?fbclid=abc",
            "headline": "EU grid overhaul accelerates (updated)",
            "source": "FT",
            "via": "FT Edit",
        })
        self.assertFalse(created2)
        self.assertEqual(updated.id, item.id)
        self.assertEqual(updated.headline, "EU grid overhaul accelerates (updated)")
        self.assertEqual(len(self.store.list()), 1)

        # Archive & unarchive
        arch = self.store.set_archived(item.id, True)
        self.assertIsNotNone(arch)
        self.assertTrue(arch.archived)
        self.assertEqual(len(self.store.list("active")), 0)
        self.assertEqual(len(self.store.list("archived")), 1)

        # Re-saving an archived item brings it back to Active
        resaved, created3 = self.store.add({
            "url": item.url,
            "headline": "EU grid overhaul accelerates",
        })
        self.assertFalse(created3)
        self.assertFalse(resaved.archived)
        self.assertEqual(len(self.store.list("active")), 1)

        # Remove by ID and missing returns None
        removed = self.store.remove(item.id)
        self.assertIsNotNone(removed)
        self.assertEqual(removed.id, item.id)
        self.assertEqual(self.store.list(), [])
        self.assertIsNone(self.store.remove(item.id))
        self.assertIsNone(self.store.set_archived(item.id, True))

    def test_url_validation_and_canonicalisation(self):
        self.assertEqual(
            canonical_url("HTTPS://Example.COM:443/article?utm_source=x&id=42#section"),
            "https://example.com/article?id=42",
        )
        self.assertEqual(
            canonical_url("http://example.com:80/news"),
            "http://example.com/news",
        )
        self.assertEqual(
            canonical_url("https://example.com:8443/news"),
            "https://example.com:8443/news",
        )
        for bad in (
            "",
            "   ",
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "ftp://example.com/file",
            "vbscript:msgbox(1)",
            "https:///missing-host",
            "http:example.com",
            "https://user:pass@example.com/private",
            "https://example.com/bad\nline",
            "https://example.com/has space",
            "https://example.com:99999/badport",
            "https://example.com/" + "a" * 2100,
        ):
            with self.assertRaises(ValidationError, msg=f"should reject {bad!r}"):
                canonical_url(bad)

    def test_id_sanitisation_and_field_caps(self):
        # URL-shaped ID (such as a BBC Story.id) is converted to a URL-safe hex ID
        item, _ = self.store.add({
            "id": "https://www.bbc.co.uk/news/world-2",
            "url": "https://www.bbc.co.uk/news/world-2",
            "headline": "World report",
        })
        self.assertNotIn("/", item.id)
        self.assertRegex(item.id, r"^[0-9a-f]{16}$")

        # Path-traversal ID falls back safely to canonical ID
        item2, _ = self.store.add({
            "id": "../../etc/passwd",
            "url": "https://example.com/safe",
            "headline": "Safe item",
        })
        self.assertNotIn("..", item2.id)
        self.assertNotIn("/", item2.id)

        # Safe custom ID is preserved
        item3, _ = self.store.add({
            "id": "custom_id-1",
            "url": "https://example.com/custom",
            "headline": "Custom ID item",
        })
        self.assertEqual(item3.id, "custom_id-1")

        # Field validations
        for bad_payload in (
            {"url": "https://example.com/1", "headline": "   "},
            {"url": "https://example.com/1", "headline": "x" * 501},
            {"url": "https://example.com/1", "headline": "Ok", "summary": "x" * 2001},
            {"url": "https://example.com/1", "headline": "Ok", "kind": "video"},
            {"url": "https://example.com/1", "headline": "Ok", "brief_date": "22-11-2026"},
            {"url": "https://example.com/1", "headline": "Ok", "brief_date": "2026-02-30"},
            {"url": "https://example.com/1", "headline": "Ok", "topics": "not-a-list"},
            {"url": "https://example.com/1", "headline": "Ok", "topics": [f"t{i}" for i in range(11)]},
            {"url": "https://example.com/1", "headline": "Ok", "archived": "yes"},
        ):
            with self.assertRaises(ValidationError, msg=f"should reject {bad_payload!r}"):
                self.store.add(bad_payload)

    def test_concurrent_saves_never_clobber_and_uses_fcntl_when_available(self):
        errors: list[BaseException] = []
        barrier = threading.Barrier(10)

        def worker(i: int) -> None:
            try:
                barrier.wait(timeout=5)
                for j in range(5):
                    self.store.add({
                        "url": f"https://news.example/article/{i}/{j}",
                        "headline": f"Headline {i}-{j}",
                        "source": "BBC",
                        "brief_date": "2026-11-22",
                    })
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        items = self.store.list()
        self.assertEqual(len(items), 50)

        # Verify fcntl.flock integration when available on POSIX
        calls: list[int] = []

        class FakeFcntl:
            LOCK_EX = 2
            LOCK_UN = 8

            @staticmethod
            def flock(_fd: int, op: int) -> None:
                calls.append(op)

        with mock.patch.object(store_mod, "fcntl", FakeFcntl):
            self.store.add({"url": "https://news.example/flock-test", "headline": "Lock test"})
        self.assertEqual(calls, [FakeFcntl.LOCK_EX, FakeFcntl.LOCK_UN])

    def test_corrupt_saved_json_quarantined_and_transient_oserror_does_not_wipe(self):
        # Seed a real item first
        self.store.add({"url": "https://example.com/keep", "headline": "Keep me"})
        original_text = self.store.path.read_text(encoding="utf-8")

        # Transient OSError must propagate and NEVER wipe saved.json on add()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("transient EACCES")):
            with self.assertRaises(PermissionError):
                self.store.list()
            with self.assertRaises(PermissionError):
                self.store.add({"url": "https://example.com/new", "headline": "New"})
        self.assertEqual(self.store.path.read_text(encoding="utf-8"), original_text)

        # Corrupt JSON must copy to saved.json.corrupt.<utc-ts>, keep saved.json in place,
        # and keep raising SavedStoreError on BOTH reads and mutations (never silently wipe!)
        self.store.path.write_text("{truncated json", encoding="utf-8")
        with self.assertLogs("brief.saved", level="ERROR"):
            with self.assertRaises(saved.SavedStoreError):
                self.store.list()
        quarantined = list(self.store.root.glob("saved.json.corrupt.*"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(encoding="utf-8"), "{truncated json")
        # saved.json MUST remain in place so subsequent add() never silently starts a 1-item file
        self.assertTrue(self.store.path.exists())
        self.assertEqual(self.store.path.read_text(encoding="utf-8"), "{truncated json")

        # Repeated read/mutation on the same corrupt file keeps raising and does NOT spam duplicate copies
        with self.assertLogs("brief.saved", level="ERROR"):
            with self.assertRaises(saved.SavedStoreError):
                self.store.add({"url": "https://example.com/after-corrupt", "headline": "Should not overwrite"})
        self.assertEqual(len(list(self.store.root.glob("saved.json.corrupt.*"))), 1)
        self.assertEqual(self.store.path.read_text(encoding="utf-8"), "{truncated json")

        # Valid JSON with individual tampered entries still skips bad entries cleanly
        self.store.path.write_text(
            json.dumps({
                "version": 1,
                "items": [
                    {"id": "bad", "url": "javascript:alert(1)", "headline": "XSS"},
                    {"id": "good", "url": "https://example.com/ok", "headline": "Valid item"},
                ],
            }),
            encoding="utf-8",
        )
        with self.assertLogs("brief.saved", level="WARNING"):
            items = self.store.list()
        self.assertEqual([i.id for i in items], ["good"])

    def test_write_unlocked_calls_fsync(self):
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=spy_fsync):
            self.store.add({"url": "https://example.com/durable", "headline": "Durable item"})
        self.assertGreaterEqual(len(fsync_calls), 1)

    def test_id_collision_with_different_url_preserves_both_items(self):
        first, created1 = self.store.add({
            "id": "shared-id",
            "url": "https://example.com/article-one",
            "headline": "Article One",
        })
        self.assertTrue(created1)
        self.assertEqual(first.id, "shared-id")

        second, created2 = self.store.add({
            "id": "shared-id",
            "url": "https://example.com/article-two",
            "headline": "Article Two",
        })
        self.assertTrue(created2)
        self.assertNotEqual(second.id, "shared-id")
        self.assertEqual(second.id, saved.canonical_id("https://example.com/article-two"))

        reloaded = SavedStore(self.store.root).list()
        self.assertEqual(len(reloaded), 2)
        by_url = {i.url: i for i in reloaded}
        self.assertEqual(by_url["https://example.com/article-one"].id, "shared-id")
        self.assertEqual(by_url["https://example.com/article-two"].id, second.id)


class _SavedServerBase(unittest.TestCase):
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
        self.store.save(_sample_brief("2026-11-22"))
        self.httpd = server.serve(self.cfg, self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        raw: bytes | None = None
        if body is not None:
            raw = body.encode("utf-8") if isinstance(body, str) else body
            hdrs.setdefault("Content-Length", str(len(raw)))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def post_json(self, path: str, payload: object, headers: dict[str, str] | None = None):
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        return self.request("POST", path, body=json.dumps(payload), headers=hdrs)


class SavedHttpApiAndPageTest(_SavedServerBase):
    def test_save_list_archive_and_delete_lifecycle_proxy_proof(self):
        # Proxy-proof even when HTTP_PROXY points to a dead address
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            status, headers, body = self.request("GET", "/api/saved")
            self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body), {"items": [], "counts": {"active": 0, "archived": 0, "total": 0}})

            same_origin = {
                "Origin": f"http://127.0.0.1:{self.port}",
                "Sec-Fetch-Site": "same-origin",
            }
            status, _, body = self.post_json(
                "/api/saved",
                {
                    "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111?utm_source=rss",
                    "headline": "EU grid overhaul accelerates",
                    "summary": "Faster permitting for interconnectors.",
                    "source": "FT",
                    "via": "FT Edit",
                    "brief_date": "2026-11-22",
                    "kind": "story",
                    "topics": ["Energy", "EU"],
                },
                headers=same_origin,
            )
            self.assertEqual(status, 201)
            created_resp = json.loads(body)
            self.assertTrue(created_resp["ok"])
            self.assertTrue(created_resp["created"])
            item_id = created_resp["item"]["id"]

            # Duplicate canonical URL returns 200 and does not duplicate
            status, _, body = self.post_json(
                "/api/saved",
                {
                    "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111#fragment",
                    "headline": "EU grid overhaul accelerates",
                    "source": "FT",
                    "via": "FT Edit",
                },
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["created"])

            # Add a second item (For later read)
            status, _, body = self.post_json(
                "/api/saved",
                {
                    "id": "read-1",
                    "url": "https://www.theguardian.com/long-read/grid-history",
                    "headline": "Inside Europe’s high-voltage backbone",
                    "summary": "A deep look at subsea cables.",
                    "source": "Guardian",
                    "brief_date": "2026-11-22",
                    "kind": "read",
                },
                headers=same_origin,
            )
            self.assertEqual(status, 201)

            # Archive first item via PATCH /api/saved/<id>
            status, _, body = self.request(
                "PATCH",
                f"/api/saved/{item_id}",
                body=json.dumps({"archived": True}),
                headers={"Content-Type": "application/json", **same_origin},
            )
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["item"]["archived"])

            # Filter active vs archived
            status, _, body = self.request("GET", "/api/saved?status=active")
            active_data = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual([i["id"] for i in active_data["items"]], ["read-1"])
            self.assertEqual(active_data["counts"], {"active": 1, "archived": 1, "total": 2})

            status, _, body = self.request("GET", "/api/saved?status=archived")
            archived_data = json.loads(body)
            self.assertEqual([i["id"] for i in archived_data["items"]], [item_id])

            # Restore via POST /api/saved/archive
            status, _, body = self.post_json(
                "/api/saved/archive",
                {"id": item_id, "archived": False},
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["item"]["archived"])

            # Delete via DELETE /api/saved/<id>
            status, _, body = self.request("DELETE", f"/api/saved/{item_id}", headers=same_origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "id": item_id})
            self.assertEqual(self.request("DELETE", f"/api/saved/{item_id}", headers=same_origin)[0], 404)

            # Delete second via POST /api/saved/remove
            status, _, body = self.post_json("/api/saved/remove", {"id": "read-1"}, headers=same_origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "id": "read-1"})
            self.assertEqual(self.post_json("/api/saved/remove", {"id": "read-1"}, headers=same_origin)[0], 404)

    def test_rejects_unsafe_urls_oversized_bodies_and_bad_payloads(self):
        # javascript: and data: URLs rejected with 400
        for bad_url in ("javascript:alert(1)", "data:text/html,<script>alert(1)</script>", "file:///etc/passwd"):
            status, _, body = self.post_json("/api/saved", {"url": bad_url, "headline": "Bad"})
            self.assertEqual(status, 400, bad_url)
            self.assertIn("error", json.loads(body))

        # Oversized body (> 16 KiB) rejected with 413 Payload Too Large
        big_body = json.dumps({
            "url": "https://example.com/big",
            "headline": "Big",
            "summary": "A" * (saved.MAX_REQUEST_BYTES + 2048),
        }).encode("utf-8")
        status, _, body = self.request(
            "POST",
            "/api/saved",
            body=big_body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)
        self.assertIn("error", json.loads(body))

        # Non-JSON Content-Type rejected with 415 (blocks simple cross-site HTML form POSTs)
        status, _, _ = self.request(
            "POST",
            "/api/saved",
            body=b"url=https://example.com&headline=Form",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 415)

        # Invalid JSON rejected with 400
        status, _, _ = self.request(
            "POST",
            "/api/saved",
            body=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)

        # Nothing leaked into saved.json
        self.assertEqual(json.loads(self.request("GET", "/api/saved")[2])["items"], [])

    def test_csrf_origin_referer_and_sec_fetch_site_protection(self):
        valid_payload = {"url": "https://example.com/csrf-test", "headline": "CSRF Test"}

        # Cross-site Origin -> 403
        status, _, _ = self.post_json("/api/saved", valid_payload, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

        # Sandboxed / null Origin -> 403
        status, _, _ = self.post_json("/api/saved", valid_payload, headers={"Origin": "null"})
        self.assertEqual(status, 403)

        # Sec-Fetch-Site cross-site & same-site -> 403
        for sfs in ("cross-site", "same-site"):
            status, _, _ = self.post_json("/api/saved", valid_payload, headers={"Sec-Fetch-Site": sfs})
            self.assertEqual(status, 403, sfs)

        # Cross-origin Referer without Origin -> 403
        status, _, _ = self.post_json("/api/saved", valid_payload, headers={"Referer": "https://evil.example/page"})
        self.assertEqual(status, 403)

        # Configured BRIEF_URL origin is accepted (behind reverse proxy)
        status, _, body = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"Origin": "https://brief.example", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 201)
        item_id = json.loads(body)["item"]["id"]

        # DELETE also enforces CSRF
        status, _, _ = self.request("DELETE", f"/api/saved/{item_id}", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("DELETE", f"/api/saved/{item_id}", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

        # Item still intact after blocked CSRF delete
        self.assertEqual(len(json.loads(self.request("GET", "/api/saved")[2])["items"]), 1)

        # Scheme mismatch against BRIEF_URL (http://brief.example vs https://brief.example) -> 403
        status, _, _ = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"Host": "brief.example", "Origin": "http://brief.example"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"Host": "brief.example", "Referer": "http://brief.example/saved"},
        )
        self.assertEqual(status, 403)

        # X-Forwarded-Proto: https blocks http:// origin for same Host -> 403
        status, _, _ = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"X-Forwarded-Proto": "https", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(status, 403)
        # Matching https scheme with X-Forwarded-Proto: https is allowed -> 200 (dedup)
        status, _, _ = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"X-Forwarded-Proto": "https", "Origin": f"https://127.0.0.1:{self.port}"},
        )
        self.assertEqual(status, 200)

        # Malformed Host / userinfo / path authority and malformed BRIEF_URL must never 500
        self.assertEqual(saved._normalize_authority("[::1", "https"), "")
        self.assertEqual(saved._normalize_authority("evil@brief.example", "https"), "")
        self.assertEqual(saved._normalize_authority("user:pass@brief.example", "https"), "")
        self.assertEqual(saved._normalize_authority("brief.example/path", "https"), "")
        self.assertEqual(saved._normalize_authority("brief.example?q=1", "https"), "")
        self.assertEqual(saved._normalize_authority("brief.example#frag", "https"), "")
        self.assertIsNotNone(saved.check_csrf({"Host": "[::1", "Origin": "https://brief.example"}, brief_url="https://[::1"))
        self.assertIsNotNone(saved.check_csrf({"Host": "evil@brief.example", "Origin": "https://brief.example"}))
        self.assertIsNotNone(saved.check_csrf({"Host": "brief.example/path", "Origin": "https://brief.example"}))
        self.assertIsNotNone(saved.check_csrf({"Host": "brief.example", "Origin": "https://evil@brief.example"}))

        status, _, _ = self.post_json(
            "/api/saved",
            valid_payload,
            headers={"Host": "[::1", "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_mutation_keepalive_framing_close_conn_and_transfer_encoding(self):
        saved_store = SavedStore(self.cfg.data_dir)
        item, _ = saved_store.add({"url": "https://example.com/keepalive", "headline": "Keepalive item"})
        empty_rfile = io.BytesIO(b"")

        # Transfer-Encoding rejected with 501 + close_conn=True for POST, PATCH, DELETE
        for method, path in (
            ("POST", "/api/saved"),
            ("PATCH", f"/api/saved/{item.id}"),
            ("DELETE", f"/api/saved/{item.id}"),
        ):
            resp = saved.dispatch_mutation(
                method,
                path,
                {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
                io.BytesIO(b"0\r\n\r\n"),
                self.cfg,
                saved_store,
            )
            self.assertIsNotNone(resp)
            self.assertEqual((resp[0], resp[4]), (501, True), f"{method} {path}")

        # Missing or malformed Content-Length -> 400 + close_conn=True
        for hdrs in (
            {"Content-Type": "application/json"},
            {"Content-Type": "application/json", "Content-Length": "abc"},
            {"Content-Type": "application/json", "Content-Length": "-5"},
        ):
            resp = saved.dispatch_mutation("POST", "/api/saved", hdrs, empty_rfile, self.cfg, saved_store)
            self.assertEqual((resp[0], resp[4]), (400, True), hdrs)

        # POST /api/saved/<unknown> -> 404 + close_conn=True
        resp = saved.dispatch_mutation(
            "POST",
            "/api/saved/unknown-id",
            {"Content-Type": "application/json", "Content-Length": "2"},
            io.BytesIO(b"{}"),
            self.cfg,
            saved_store,
        )
        self.assertEqual((resp[0], resp[4]), (404, True))

        # 405 Method Not Allowed on /api/saved -> close_conn=True
        resp = saved.dispatch_mutation(
            "DELETE", "/api/saved", {"Content-Length": "2"}, io.BytesIO(b"{}"), self.cfg, saved_store
        )
        self.assertEqual((resp[0], resp[4]), (405, True))

        # PATCH on nested invalid path -> 404 + close_conn=True
        resp = saved.dispatch_mutation(
            "PATCH",
            "/api/saved/a/b",
            {"Content-Type": "application/json", "Content-Length": "2"},
            io.BytesIO(b"{}"),
            self.cfg,
            saved_store,
        )
        self.assertEqual((resp[0], resp[4]), (404, True))

        # DELETE with non-zero Content-Length -> close_conn=True
        resp = saved.dispatch_mutation(
            "DELETE",
            f"/api/saved/{item.id}",
            {"Content-Length": "5"},
            io.BytesIO(b"hello"),
            self.cfg,
            saved_store,
        )
        self.assertTrue(resp[4])

        # Verify over live HTTP/1.1 socket that Transfer-Encoding closes connection cleanly
        status, headers, _ = self.request(
            "POST",
            "/api/saved",
            headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            body=b"0\r\n\r\n",
        )
        self.assertEqual(status, 501)
        self.assertEqual(headers.get("Connection", "").lower(), "close")

    def test_markdown_endpoints_and_pagination_and_a11y(self):
        saved_store = SavedStore(self.cfg.data_dir)
        items = []
        for idx in range(5):
            it, _ = saved_store.add({
                "id": f"item-{idx}",
                "url": f"https://example.com/item/{idx}",
                "headline": f"Story number {idx}",
                "summary": f"Summary {idx}",
                "source": "BBC",
                "brief_date": "2026-11-22",
                "topics": ["Energy"],
                "archived": idx >= 3,
            })
            items.append(it)

        # GET /api/saved.md returns text/markdown with frontmatter
        status, headers, body = self.request("GET", "/api/saved.md")
        self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"]), (200, "text/markdown; charset=utf-8", "no-store"))
        md_all = body.decode("utf-8")
        self.assertIn("type: reference\n", md_all)
        self.assertIn("active: 3\n", md_all)
        self.assertIn("archived: 2\n", md_all)

        # GET /api/saved/<id>.md returns single-item Markdown; unknown returns 404 JSON
        status, headers, body = self.request("GET", "/api/saved/item-0.md")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/markdown; charset=utf-8"))
        self.assertIn("# Story number 0", body.decode("utf-8"))
        status_404, headers_404, _ = self.request("GET", "/api/saved/does-not-exist.md")
        self.assertEqual((status_404, headers_404["Content-Type"]), (404, "application/json"))

        # API pagination (?page=&limit=) slices before serialising to dicts
        with mock.patch.object(SavedItem, "to_dict", wraps=SavedItem.to_dict, autospec=True) as spy_to_dict:
            status, _, body = self.request("GET", "/api/saved?page=2&limit=2")
        self.assertEqual(status, 200)
        paged = json.loads(body)
        self.assertEqual(len(paged["items"]), 2)
        self.assertEqual((paged["page"], paged["limit"], paged["total_pages"]), (2, 2, 3))
        self.assertEqual(spy_to_dict.call_count, 2)

        # saved_page handles malformed URLs raising ValueError in render.safe_url defensively
        bad_url_item = SavedItem(
            id="bad-ipv6",
            url="http://[::1",
            headline="Malformed URL item",
            saved_at="2026-11-22T08:00:00+00:00",
        )
        rendered_bad = saved.saved_page([bad_url_item])
        self.assertIn("Malformed URL item", rendered_bad)
        self.assertNotIn("[::1", rendered_bad)

        # SAVED_PAGE_JS uses Safari-safe ClipboardItem Promise<Blob>, checks execCommand return value,
        # and cancels prior flash timer
        self.assertIn("ClipboardItem", saved.SAVED_PAGE_JS)
        self.assertIn('document.execCommand("copy")', saved.SAVED_PAGE_JS)
        self.assertIn("clearTimeout", saved.SAVED_PAGE_JS)
        self.assertIn("copy failed", saved.SAVED_PAGE_JS)

        # HTML pagination (?page=2&limit=2)
        status, _, body = self.request("GET", "/saved?page=2&limit=2")
        self.assertEqual(status, 200)
        page_html = body.decode("utf-8")
        self.assertIn("Page 2 of 3", page_html)
        self.assertIn('href="/saved?page=1&amp;limit=2"', page_html)
        self.assertIn('href="/saved?page=3&amp;limit=2"', page_html)
        self.assertEqual(len(re.findall(r'<article class="item"', page_html)), 2)

        # Verify mobile/print CSS rules and headline-scoped aria-labels
        self.assertIn("row-gap: 8px", page_html)
        self.assertIn("--num-col: 72px", page_html)
        self.assertIn(".saved-archived .item h3, .saved-archived .item p { opacity: 1 !important; }", page_html)
        self.assertNotIn("data-md=", page_html)
        self.assertIn('aria-label="Copy as Markdown: Story number', page_html)
        self.assertIn('aria-label="Remove: Story number', page_html)

    def test_corrupt_saved_json_returns_500_on_api_and_exits_1_on_cli(self):
        saved_store = SavedStore(self.cfg.data_dir)
        saved_store.path.write_text("{corrupt", encoding="utf-8")
        with self.assertLogs("brief.saved", level="ERROR"):
            status, headers, body = self.request("GET", "/api/saved")
        self.assertEqual((status, headers["Content-Type"]), (500, "application/json"))
        self.assertIn("error", json.loads(body))
        # saved.json stays in place; a follow-up POST MUST ALSO fail with 500 (never silently wipe!)
        self.assertTrue(saved_store.path.exists())

        with self.assertLogs("brief.saved", level="ERROR"):
            status, headers, body = self.post_json(
                "/api/saved",
                {"url": "https://example.com/x", "headline": "X"},
                headers={"Origin": f"http://127.0.0.1:{self.port}"},
            )
        self.assertEqual((status, headers["Content-Type"]), (500, "application/json"))
        self.assertIn("error", json.loads(body))
        self.assertEqual(len(list(saved_store.root.glob("saved.json.corrupt.*"))), 1)
        self.assertEqual(saved_store.path.read_text(encoding="utf-8"), "{corrupt")

        # GET /saved handles SavedStoreError cleanly with 500 HTML directly in dispatch_get
        with self.assertLogs("brief.saved", level="ERROR"):
            resp = saved.dispatch_get("/saved", "", saved_store, tweaks=False)
        self.assertIsNotNone(resp)
        self.assertEqual((resp[0], resp[2], resp[3]), (500, "text/html; charset=utf-8", "no-store"))
        self.assertIn("Could not load", resp[1])

        saved_store.path.write_text("{corrupt-cli", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"DATA_DIR": str(self.cfg.data_dir), "TZ": "Europe/Amsterdam", "NTFY_URL": ""}),
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertLogs("brief.saved", level="ERROR"),
        ):
            code = cli.main(["saved", "list"])
        self.assertEqual(code, 1)
        self.assertIn("Storage error", err.getvalue())

    def test_saved_page_rendering_xss_escaping_and_strict_csp(self):
        # Empty /saved page renders cleanly with strict CSP
        status, headers, body = self.request("GET", "/saved")
        self.assertEqual(status, 200)
        self.assertIn("Nothing saved yet", body.decode("utf-8"))

        # Seed active item (with XSS attempt) and archived item
        saved_store = SavedStore(self.cfg.data_dir)
        active, _ = saved_store.add({
            "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
            "headline": 'Markets <script>alert("xss")</script> rally',
            "summary": 'Summary with <img src=x onerror=alert(1)> & "quotes".',
            "source": "FT",
            "via": "FT Edit",
            "brief_date": "2026-11-22",
            "kind": "story",
            "topics": ["Energy", "US markets"],
        })
        arch, _ = saved_store.add({
            "url": "https://www.theguardian.com/long-read/grid-history",
            "headline": "Archived long read",
            "summary": "Worth revisiting.",
            "source": "Guardian",
            "brief_date": "2026-11-21",
            "kind": "read",
            "archived": True,
        })

        # Verify /saved and / both satisfy strict SHA-256 CSP and connect-src 'self'
        for route in ("/saved", "/", "/2026-11-22"):
            status, headers, body = self.request("GET", route)
            self.assertEqual(status, 200, route)
            csp = headers["Content-Security-Policy"]
            self.assertIn("connect-src 'self'", csp, route)
            m = re.search(r"script-src\s+([^;]+)", csp)
            self.assertIsNotNone(m, csp)
            script_src = m.group(1)
            self.assertNotIn("'unsafe-inline'", script_src, route)

            page = body.decode("utf-8")
            scripts = SCRIPT_RE.findall(page)
            self.assertGreaterEqual(len(scripts), 3, route)
            for script_body in scripts:
                expected = "'sha256-" + base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii") + "'"
                self.assertIn(expected, script_src, f"missing CSP script hash on {route}")

        # Inspect /saved HTML details
        _, _, body = self.request("GET", "/saved")
        page = body.decode("utf-8")
        self.assertNotIn('<script>alert("xss")</script>', page)
        self.assertNotIn("<img src=x onerror=alert(1)>", page)
        self.assertIn("Markets &lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; rally", page)
        self.assertIn('id="active"', page)
        self.assertIn('id="archived"', page)
        self.assertIn("22 Nov", page)
        self.assertIn("21 Nov", page)
        self.assertIn("FT Edit", page)
        self.assertIn("Guardian", page)
        self.assertIn("Copy reading list as Markdown", page)
        self.assertIn("Copy as Markdown", page)
        self.assertIn(f'data-saved-id="{active.id}"', page)
        self.assertIn(f'data-saved-id="{arch.id}"', page)
        self.assertIn("Archive", page)
        self.assertIn("Restore", page)
        self.assertIn("Remove", page)

        # /saved must NOT inline bloated data-md attributes; Markdown comes from /api/saved*.md
        self.assertNotIn("data-md=", page)
        self.assertIn('data-copy-all-md data-md-url="/api/saved.md"', page)
        self.assertIn('aria-label="Copy as Markdown: Markets &lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; rally"', page)
        self.assertIn('aria-label="Archive: Markets &lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; rally"', page)
        self.assertIn('aria-label="Restore: Archived long read"', page)

        # Verify Obsidian YAML frontmatter via /api/saved.md endpoint
        status_md, headers_md, body_md = self.request("GET", "/api/saved.md")
        self.assertEqual((status_md, headers_md["Content-Type"]), (200, "text/markdown; charset=utf-8"))
        decoded_md = body_md.decode("utf-8")
        self.assertIn("type: reference\n", decoded_md)
        self.assertIn("status: active\n", decoded_md)
        self.assertIn("source: news-brief\n", decoded_md)
        self.assertIn("topic: [energy, us-markets]\n", decoded_md)

        # Inspect brief page (/) bookmark toggles on stories + For later reads + Copy as Markdown
        _, _, brief_body = self.request("GET", "/")
        brief_html = brief_body.decode("utf-8")
        self.assertIn('href="/saved"', brief_html)
        self.assertIn("data-copy-brief-md", brief_html)
        self.assertIn('data-kind="story"', brief_html)
        self.assertIn('data-kind="read"', brief_html)
        save_buttons = re.findall(r"<button[^>]+data-save-btn", brief_html)
        self.assertEqual(len(save_buttons), 3)  # 2 stories + 1 For later read


class SavedTweaksCspTest(_SavedServerBase):
    tweaks = "1"

    def test_saved_page_csp_green_with_tweaks_enabled(self):
        status, headers, body = self.request("GET", "/saved")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        m = re.search(r"script-src\s+([^;]+)", csp)
        self.assertIsNotNone(m)
        script_src = m.group(1)
        self.assertNotIn("'unsafe-inline'", script_src)
        scripts = SCRIPT_RE.findall(body.decode("utf-8"))
        self.assertEqual(len(scripts), 4)  # THEME_EARLY, THEME_SWITCH, SAVED_PAGE_JS, TWEAKS
        for script_body in scripts:
            expected = "'sha256-" + base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii") + "'"
            self.assertIn(expected, script_src)


class ObsidianExportAndCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.vault_dir = Path(self.tmp.name) / "vault"
        self.env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "TZ": "Europe/Amsterdam",
                "NTFY_URL": "",
                "BRIEF_URL": "https://brief.example",
            },
        )
        self.env.start()
        self.store = Store(self.data_dir)
        self.saved_store = SavedStore(self.data_dir)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_export_obsidian_frontmatter_idempotency_and_preserves_unrelated_files(self):
        self.store.save(_sample_brief("2026-11-22"))
        self.saved_store.add({
            "id": "story-1",
            "url": "https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
            "headline": "EU grid overhaul accelerates",
            "summary": "Ministers agreed faster permitting.",
            "source": "FT",
            "via": "FT Edit",
            "brief_date": "2026-11-22",
            "kind": "story",
            "topics": ["Energy", "EU"],
        })
        self.saved_store.add({
            "id": "read-1",
            "url": "https://www.theguardian.com/long-read/grid-history",
            "headline": "Inside Europe’s high-voltage backbone",
            "summary": "A deep look at subsea cables.",
            "source": "Guardian",
            "brief_date": "2026-11-21",
            "kind": "read",
            "archived": True,
        })

        # Unrelated user file in vault must never be clobbered
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        unrelated = self.vault_dir / "personal-notes.md"
        unrelated.write_text("# Keep me untouched\n", encoding="utf-8")

        # First export writes both lowercase-kebab-case notes
        code, out, err = self.run_cli("export", "--obsidian", str(self.vault_dir))
        self.assertEqual((code, err), (0, ""))
        brief_note = self.vault_dir / "2026-11-22-morning-brief.md"
        saved_note = self.vault_dir / "saved-reading-list.md"
        self.assertTrue(brief_note.exists())
        self.assertTrue(saved_note.exists())
        self.assertIn("written", out)

        brief_md = brief_note.read_text(encoding="utf-8")
        self.assertTrue(brief_md.startswith("---\n"))
        self.assertIn("type: reference\n", brief_md)
        self.assertIn("status: active\n", brief_md)
        self.assertIn("topic: [energy, eu, us-markets]\n", brief_md)
        self.assertIn("date: 2026-11-22\n", brief_md)
        self.assertIn("source: news-brief\n", brief_md)
        self.assertIn('url: "https://brief.example/2026-11-22"\n', brief_md)
        self.assertIn("# Morning Brief — Sun 22 Nov 2026", brief_md)
        self.assertIn("## For the weekend", brief_md)

        saved_md = saved_note.read_text(encoding="utf-8")
        self.assertTrue(saved_md.startswith("---\n"))
        self.assertIn("type: reference\n", saved_md)
        self.assertIn("status: active\n", saved_md)
        self.assertIn("topic: [energy, eu]\n", saved_md)
        self.assertIn("source: news-brief\n", saved_md)
        self.assertIn("## Active", saved_md)
        self.assertIn("## Archived", saved_md)
        self.assertIn("FT Edit · 22 Nov", saved_md)
        self.assertIn("Guardian · 21 Nov", saved_md)

        # Strict idempotency: backdate mtimes and re-run -> files NOT rewritten, mtimes preserved!
        sentinel_ns = 1_700_000_000_000_000_000
        os.utime(brief_note, ns=(sentinel_ns, sentinel_ns))
        os.utime(saved_note, ns=(sentinel_ns, sentinel_ns))

        code2, out2, _ = self.run_cli("export", "--obsidian", str(self.vault_dir))
        self.assertEqual(code2, 0)
        self.assertNotIn("written", out2)
        self.assertIn("unchanged", out2)
        self.assertEqual(brief_note.stat().st_mtime_ns, sentinel_ns)
        self.assertEqual(saved_note.stat().st_mtime_ns, sentinel_ns)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "# Keep me untouched\n")

        # Updating saved list rewrites ONLY saved-reading-list.md, keeping brief note untouched
        self.saved_store.set_archived("story-1", True)
        code3, _, _ = self.run_cli("export", "--obsidian", str(self.vault_dir))
        self.assertEqual(code3, 0)
        self.assertEqual(brief_note.stat().st_mtime_ns, sentinel_ns)
        self.assertNotEqual(saved_note.stat().st_mtime_ns, sentinel_ns)
        self.assertIn("active: 0\n", saved_note.read_text(encoding="utf-8"))

    def test_export_obsidian_saved_only_and_date_flags(self):
        # --saved-only works even when there are zero briefs on disk
        self.saved_store.add({
            "url": "https://example.com/solo",
            "headline": "Solo saved read",
            "source": "BBC",
            "topics": ["Science"],
        })
        only_dir = Path(self.tmp.name) / "saved-only-vault"
        code, _, _ = self.run_cli("export", "--obsidian", str(only_dir), "--saved-only")
        self.assertEqual(code, 0)
        self.assertEqual([p.name for p in only_dir.iterdir()], ["saved-reading-list.md"])
        self.assertIn("topic: [science]\n", (only_dir / "saved-reading-list.md").read_text(encoding="utf-8"))

        # --date exports only that date's brief and fails cleanly on missing date
        self.store.save(_sample_brief("2026-11-22"))
        date_dir = Path(self.tmp.name) / "date-only-vault"
        code, _, _ = self.run_cli("export", "--obsidian", str(date_dir), "--date", "2026-11-22")
        self.assertEqual(code, 0)
        self.assertEqual([p.name for p in date_dir.iterdir()], ["2026-11-22-morning-brief.md"])

        code_missing, _, err_missing = self.run_cli("export", "--obsidian", str(date_dir), "--date", "2020-01-01")
        self.assertEqual(code_missing, 1)
        self.assertIn("2020-01-01", err_missing)

        # Combining --saved-only and --date returns exit 1 cleanly
        code_both, _, err_both = self.run_cli(
            "export", "--obsidian", str(date_dir), "--saved-only", "--date", "2026-11-22"
        )
        self.assertEqual(code_both, 1)
        self.assertIn("cannot be used together", err_both)

    def test_saved_cli_subcommand_end_to_end(self):
        code, out, _ = self.run_cli("saved")
        self.assertEqual(code, 0)
        self.assertIn("No saved items.", out)

        # Reject javascript: URL via CLI
        code, _, err = self.run_cli("saved", "add", "javascript:alert(1)", "--headline", "Nope")
        self.assertEqual(code, 1)
        self.assertIn("http or https", err)

        # Add item via CLI
        code, out, _ = self.run_cli(
            "saved",
            "add",
            "https://www.bbc.co.uk/news/science-1",
            "--headline",
            "Battery storage hits record",
            "--source",
            "BBC",
            "--date",
            "2026-11-22",
            "--topic",
            "Energy",
            "--json",
        )
        self.assertEqual(code, 0)
        added = json.loads(out)
        self.assertTrue(added["ok"])
        item_id = added["item"]["id"]

        # List active via `saved --json` AND `saved --json list` (no child parser flag shadowing!)
        code, out, _ = self.run_cli("saved", "--json")
        self.assertEqual(code, 0)
        listed = json.loads(out)
        self.assertEqual(listed["counts"], {"active": 1, "archived": 0, "total": 1})
        self.assertEqual(listed["items"][0]["id"], item_id)

        code, out, _ = self.run_cli("saved", "--json", "list")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["items"][0]["id"], item_id)

        # Re-adding same URL without optional flags preserves stored summary/via/topics/kind
        self.saved_store.add({
            "url": "https://www.bbc.co.uk/news/science-1",
            "headline": "Battery storage hits record",
            "summary": "Keep this summary",
            "source": "BBC",
            "via": "Special",
            "kind": "read",
            "topics": ["Energy", "Tech"],
        })
        code, out, _ = self.run_cli(
            "saved", "add", "https://www.bbc.co.uk/news/science-1",
            "--headline", "Battery storage hits new record", "--json",
        )
        self.assertEqual(code, 0)
        readded = json.loads(out)["item"]
        self.assertEqual(readded["headline"], "Battery storage hits new record")
        self.assertEqual(readded["summary"], "Keep this summary")
        self.assertEqual(readded["via"], "Special")
        self.assertEqual(readded["kind"], "read")
        self.assertEqual(readded["topics"], ["Energy", "Tech"])

        # saved list reads store ONCE under lock
        with mock.patch.object(SavedStore, "list", wraps=self.saved_store.list) as spy_list:
            code, _, _ = self.run_cli("saved", "list", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(spy_list.call_count, 1)

        # Archive, list archived, unarchive, remove
        self.assertEqual(self.run_cli("saved", "archive", item_id)[0], 0)
        code, out, _ = self.run_cli("saved", "--archived", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["items"]), 1)

        code, out, _ = self.run_cli("saved", "--archived", "--json", "list")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["items"]), 1)

        self.assertEqual(self.run_cli("saved", "unarchive", item_id)[0], 0)
        self.assertEqual(self.run_cli("saved", "remove", item_id)[0], 0)
        self.assertEqual(self.run_cli("saved", "remove", item_id)[0], 1)

    def test_export_obsidian_rejects_tampered_brief_date_traversal(self):
        bad_brief = _sample_brief("2026-11-22")
        bad_brief.date = "../../etc/evil"
        fake_store = mock.Mock()
        fake_store.latest.return_value = bad_brief
        fake_store.load.return_value = bad_brief
        with self.assertRaises(ValueError):
            saved.export_obsidian(self.vault_dir, fake_store, self.saved_store, TZ)
        # With explicit --date, validated day is used as filename (no traversal)
        written, _ = saved.export_obsidian(self.vault_dir, fake_store, self.saved_store, TZ, day="2026-11-22")
        self.assertEqual([p.name for p in written], ["2026-11-22-morning-brief.md"])


class CanonicalExportTest(unittest.TestCase):
    def test_format_brief_markdown_frontmatter_nfkd_urls_and_paywalled_also(self):
        from brief import export

        brief = Brief(
            date="2026-11-18",  # Wednesday -> "## For later"
            issued="2026-11-18T07:00:00+01:00",
            window_start="2026-11-17T07:00:00+01:00",
            window_end="2026-11-18T07:00:00+01:00",
            candidates=88,
            stories=[
                Story(
                    id="s1",
                    url="https://en.wikipedia.org/wiki/Mercury_(planet)?q=a b",
                    headline="Culiacán\nreport [urgent]\x07",
                    summary="Summary line.",
                    weight=5,
                    topics=["Culiacán", "São Paulo"],
                    place="Sinaloa",
                    published="2026-11-18T05:30:00+00:00",
                    also=[
                        Also(url="https://www.ft.com/content/paywalled", source="FT", access="paywalled"),
                        Also(url="https://en.wikipedia.org/wiki/Copper_(element)", source="BBC", access="free"),
                        Also(url="javascript:alert(1)", source="Evil", access="free"),
                        Also(url="http://[::1", source="Malformed", access="free"),
                    ],
                    source="BBC",
                    access="free",
                ),
                Story(
                    id="s2",
                    url="javascript:alert(2)",
                    headline="Unsafe story URL",
                    summary="No link should be emitted.",
                    weight=3,
                    topics=["Energy"],
                    place="",
                    published="2026-11-18T04:00:00+00:00",
                    also=[],
                    source="Guardian",
                    access="free",
                ),
            ],
            lines=[
                Line("l1", "https://example.com/a_(b)", "Brief\nline\x00note.", "2026-11-18T03:00:00+00:00", source="DW", access="free"),
                Line("l2", "data:text/html,boom", "Unsafe line URL.", "2026-11-18T03:00:00+00:00", source="DW", access="free"),
            ],
            reads=[
                Read("r1", "https://example.com/read_(1)", "Deep\tdive [1]", "Long note.", "2026-11-18T02:00:00+00:00", source="Guardian", access="free"),
                Read("r2", "http://[::1", "Bad IPv6 read", "Note.", "2026-11-18T02:00:00+00:00", source="Guardian", access="free"),
            ],
            writer="claude-opus-5-5 (Claude)",
            failures=["FT markets: timed out"],
        )

        md = export.format_brief_markdown(brief, TZ, "https://brief.example/")
        self.assertTrue(md.startswith("---\n"))
        self.assertIn('title: "Morning Brief — 18 Nov 2026"\n', md)
        self.assertIn("type: reference\n", md)
        self.assertIn("status: active\n", md)
        self.assertIn("topic: [culiacan, sao-paulo, energy]\n", md)
        self.assertIn("date: 2026-11-18\n", md)
        self.assertIn('issued: "2026-11-18T07:00:00+01:00"\n', md)
        self.assertIn('writer: "claude-opus-5-5 (Claude)"\n', md)
        self.assertIn('outlets: ["BBC", "Guardian", "DW"]\n', md)
        self.assertIn("stories: 2\n", md)
        self.assertIn("lines: 2\n", md)
        self.assertIn("reads: 2\n", md)
        self.assertIn("candidates: 88\n", md)
        self.assertIn("source: news-brief\n", md)
        self.assertIn('url: "https://brief.example/2026-11-18"\n', md)

        # Parentheses and spaces percent-encoded in link destinations; control chars stripped
        self.assertIn("[Culiacán report \\[urgent\\]](https://en.wikipedia.org/wiki/Mercury_%28planet%29?q=a%20b)", md)
        self.assertIn("[BBC](https://en.wikipedia.org/wiki/Copper_%28element%29)", md)
        self.assertIn("[DW](https://example.com/a_%28b%29)", md)
        self.assertIn("**[Deep dive \\[1\\]](https://example.com/read_%281%29)**", md)

        # Paywalled also & unsafe URLs excluded
        self.assertNotIn("paywalled", md)
        self.assertNotIn("javascript:", md)
        self.assertNotIn("data:text/html", md)
        self.assertNotIn("[::1", md)
        self.assertIn("### 2. Unsafe story URL — Guardian", md)
        self.assertIn("- Unsafe line URL. (DW)", md)
        self.assertIn("- **Bad IPv6 read** (Guardian)", md)

        # Sections & Run notes
        self.assertIn("## Stories", md)
        self.assertIn("## Also", md)
        self.assertIn("## For later", md)
        self.assertIn("> [!warning] Run notes\n> - FT markets: timed out", md)

        # Unsafe brief_url is never emitted; whitespace around valid brief_url is stripped
        md_bad_url = export.format_brief_markdown(brief, TZ, "javascript:alert(1)")
        self.assertNotIn("javascript:", md_bad_url)
        md_ws_url = export.format_brief_markdown(brief, TZ, "  https://brief.example/  ")
        self.assertIn('url: "https://brief.example/2026-11-18"\n', md_ws_url)

        # Backslash in URL is percent-encoded as %5C so it cannot escape ) in CommonMark
        self.assertEqual(
            export.safe_md_url(r"https://example.com/a\b(c)"),
            "https://example.com/a%5Cb%28c%29",
        )

        # Non-ISO date is emitted as a quoted YAML scalar
        weird_brief = _sample_brief("2026-11-22")
        weird_brief.date = "2026: bad"
        weird_md = export.format_brief_markdown(weird_brief, TZ)
        self.assertIn('date: "2026: bad"\n', weird_md)

    def test_write_if_changed_writes_lf_newlines(self):
        from brief import export

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "lf-note.md"
            self.assertTrue(export.write_if_changed(dest, "line1\nline2\n"))
            raw = dest.read_bytes()
            self.assertEqual(raw, b"line1\nline2\n")
            self.assertNotIn(b"\r\n", raw)

    def test_format_saved_item_and_list_markdown(self):
        from brief import export

        item = SavedItem(
            id="id1",
            url="https://en.wikipedia.org/wiki/Culiac%C3%A1n_(city)",
            headline="Culiacán\nreport [draft]",
            summary="Important context.",
            source="BBC",
            via="",
            brief_date="2026-11-22",
            kind="story",
            topics=["Culiacán", "Energy"],
            saved_at="2026-11-22T08:00:00+00:00",
            archived=False,
        )
        bad_item = SavedItem(
            id="id2",
            url="javascript:alert(1)",
            headline="Bad link",
            summary="",
            source="BBC",
            saved_at="2026-11-21T08:00:00+00:00",
            archived=True,
        )
        one = export.format_saved_item_markdown(item)
        self.assertIn("topic: [culiacan, energy]\n", one)
        self.assertIn("[BBC](https://en.wikipedia.org/wiki/Culiac%C3%A1n_%28city%29)", one)
        self.assertIn("# Culiacán report \\[draft\\]", one)

        listing = export.format_saved_list_markdown([item, bad_item])
        self.assertIn("topic: [culiacan, energy]\n", listing)
        self.assertIn("**[Culiacán report \\[draft\\]](https://en.wikipedia.org/wiki/Culiac%C3%A1n_%28city%29)**", listing)
        self.assertNotIn("javascript:", listing)
        self.assertIn("- **Bad link**", listing)

    def test_write_if_changed_fsync_and_refuses_symlinks(self):
        from brief import export

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "note.md"
            fsync_calls: list[int] = []
            real_fsync = os.fsync

            def spy_fsync(fd: int) -> None:
                fsync_calls.append(fd)
                real_fsync(fd)

            with mock.patch("os.fsync", side_effect=spy_fsync):
                self.assertTrue(export.write_if_changed(dest, "# Hello\n"))
                self.assertEqual(len(fsync_calls), 1)
                self.assertFalse(export.write_if_changed(dest, "# Hello\n"))
                self.assertEqual(len(fsync_calls), 1)
                self.assertTrue(export.write_if_changed(dest, "# Updated\n"))
                self.assertEqual(len(fsync_calls), 2)

            # Symlink refusal (test real symlink if OS permits, plus deterministic mock check)
            target = Path(tmp) / "target.md"
            target.write_text("original", encoding="utf-8")
            link = Path(tmp) / "link.md"
            created_real_symlink = False
            try:
                link.symlink_to(target)
                created_real_symlink = True
            except OSError:
                pass
            if created_real_symlink:
                with self.assertRaises(OSError):
                    export.write_if_changed(link, "overwritten")
                self.assertEqual(target.read_text(encoding="utf-8"), "original")

            with mock.patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(OSError):
                    export.write_if_changed(dest, "nope")
                self.assertEqual(dest.read_text(encoding="utf-8"), "# Updated\n")

class NormaliseIdTest(unittest.TestCase):
    URL = "https://example.com/article"

    def test_keeps_a_safe_id(self):
        self.assertEqual(saved.normalise_id(" story-1.a_b ", self.URL), "story-1.a_b")

    def test_falls_back_to_the_canonical_id(self):
        fallback = saved.canonical_id(self.URL)
        for raw in (None, 7, "", "   ", "../etc", "a..b", "has/slash", "-leading", "x" * 65):
            with self.subTest(raw=raw):
                self.assertEqual(saved.normalise_id(raw, self.URL), fallback)

    def test_private_alias_is_gone(self):
        self.assertFalse(hasattr(saved, "_normalise_id"))



if __name__ == "__main__":
    unittest.main()
