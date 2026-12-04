from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from brief import syndication
from brief.index import BriefMeta
from brief.model import Also, Brief, Line, Read, Story

TZ = ZoneInfo("Europe/Amsterdam")
ATOM_NS = {"a": syndication.ATOM_NS}


def _brief(day: str = "2026-11-22", **overrides) -> Brief:
    base = dict(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=42,
        stories=[
            Story(
                id="s-1",
                url="https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                headline="EU & UK agree <grid> pact",
                summary="Ministers backed new interconnectors & lower tariffs.",
                weight=5,
                topics=["Energy", "EU"],
                place="Brussels",
                published=f"{day}T05:30:00+00:00",
                also=[Also("https://www.dw.com/en/grid", "DW", "free")],
                source="FT",
                access="unlocked",
                via="FT Edit",
            ),
            Story(
                id="s-2",
                url="https://www.bbc.co.uk/news/world-2",
                headline="Markets steady after rate hold",
                summary="Bond yields eased across Europe.",
                weight=3,
                topics=["EU", "Markets"],
                place="London",
                published=f"{day}T04:00:00+00:00",
                also=[],
                source="BBC",
                access="free",
            ),
        ],
        lines=[
            Line("l-1", "https://www.politico.eu/article/1", "A brief line <tag>.", f"{day}T03:00:00+00:00", "Politico Europe", "free"),
        ],
        reads=[
            Read("r-1", "https://www.theguardian.com/long-read/1", "Long read <essay>", "Worth reading & sharing.", f"{day}T02:00:00+00:00", "Guardian", "free"),
        ],
        writer="claude-opus-5-5 (Claude)",
        failures=[],
    )
    base.update(overrides)
    return Brief(**base)


class AtomAndJsonFeedTest(unittest.TestCase):
    def test_atom_feed_empty_and_populated_structure_and_xml_escaping(self):
        empty_xml = syndication.atom_feed([], "https://brief.example/")
        root = ET.fromstring(empty_xml)
        self.assertEqual(root.tag, f"{{{syndication.ATOM_NS}}}feed")
        self.assertEqual(root.findtext("a:id", namespaces=ATOM_NS), "https://brief.example/feed.xml")
        self.assertEqual(root.findall("a:entry", ATOM_NS), [])

        dirty = _brief(
            "2026-11-01",
            stories=[
                Story(
                    id="ctrl-1",
                    url="https://www.bbc.co.uk/news/ok",
                    headline="Headline\x00with\x07ctrl & <tags>",
                    summary="Summary\x08text <b>bold</b>",
                    weight=5,
                    topics=["Climate", "EU"],
                    place="London",
                    published="2026-11-01T05:00:00+00:00",
                    source="BBC",
                    access="free",
                )
            ],
            lines=[],
            reads=[],
        )
        xml_bytes = syndication.atom_feed([dirty, _brief("2026-11-22")], "https://brief.example")
        root = ET.fromstring(xml_bytes)
        entries = root.findall("a:entry", ATOM_NS)
        self.assertEqual(len(entries), 2)
        self.assertIn("1 Nov", entries[0].findtext("a:title", namespaces=ATOM_NS))
        self.assertNotIn("01 Nov", entries[0].findtext("a:title", namespaces=ATOM_NS))
        self.assertNotIn("\x00", entries[0].findtext("a:title", namespaces=ATOM_NS))
        content = entries[0].findtext("a:content", namespaces=ATOM_NS)
        self.assertIn("&lt;tags&gt;", content)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", content)
        self.assertNotIn("<b>bold</b>", content)
        cats = [c.attrib["term"] for c in entries[0].findall("a:category", ATOM_NS)]
        self.assertEqual(cats, ["climate", "eu"])

    def test_json_feed_v11_structure_and_single_brief_json(self):
        b = _brief("2026-11-22")
        doc = json.loads(syndication.json_feed([b], "https://brief.example"))
        self.assertEqual(doc["version"], "https://jsonfeed.org/version/1.1")
        self.assertEqual(doc["home_page_url"], "https://brief.example/")
        self.assertEqual(doc["feed_url"], "https://brief.example/feed.json")
        self.assertEqual(len(doc["items"]), 1)
        item = doc["items"][0]
        self.assertEqual(item["url"], "https://brief.example/2026-11-22")
        self.assertEqual(item["tags"], ["Energy", "EU", "Markets"])
        self.assertIn("EU &amp; UK agree &lt;grid&gt; pact", item["content_html"])
        self.assertIn("https://www.ft.com/content/11111111-1111-1111-1111-111111111111", item["content_text"])

        single = syndication.brief_json(b, "https://brief.example")
        self.assertEqual(single["date"], "2026-11-22")
        self.assertEqual(single["page"], "https://brief.example/2026-11-22")
        self.assertEqual(single["lead"]["headline"], "EU & UK agree <grid> pact")

    def test_short_date_reuses_render_short_date(self):
        from unittest import mock
        from brief import render

        self.assertEqual(syndication._short_date("2026-11-01"), "1 Nov")
        self.assertEqual(syndication._short_date("not-a-date"), "not-a-date")
        with mock.patch.object(render, "short_date", return_value="MOCKED") as spy:
            self.assertEqual(syndication._short_date("2026-11-01"), "MOCKED")
            spy.assert_called_once()

    def test_neutralizes_javascript_data_and_malformed_ipv6_urls_in_feeds(self):
        malicious = _brief(
            "2026-11-22",
            stories=[
                Story(
                    id="bad-1",
                    url="javascript:alert('lead')",
                    headline="JS Lead <script>x</script>",
                    summary="Lead summary.",
                    weight=5,
                    topics=["Security"],
                    place="London",
                    published="2026-11-22T05:00:00+00:00",
                    also=[Also("javascript:alert('also')", "EvilAlso", "free")],
                    source="BBC",
                    access="free",
                ),
                Story(
                    id="bad-2",
                    url="data:text/html,<script>alert(2)</script>",
                    headline="Data Story",
                    summary="Data summary.",
                    weight=4,
                    topics=["Security"],
                    place="Paris",
                    published="2026-11-22T04:00:00+00:00",
                    source="DW",
                    access="free",
                ),
                Story(
                    id="bad-3",
                    url="http://[bad",
                    headline="Broken IPv6 Story",
                    summary="IPv6 summary.",
                    weight=3,
                    topics=["Security"],
                    place="Berlin",
                    published="2026-11-22T03:00:00+00:00",
                    source="Guardian",
                    access="free",
                ),
            ],
            lines=[
                Line("l-bad-1", "javascript:alert('line')", "JS Line", "2026-11-22T02:00:00+00:00", "BBC", "free"),
                Line("l-bad-2", "http://[bad", "IPv6 Line", "2026-11-22T02:00:00+00:00", "DW", "free"),
            ],
            reads=[
                Read("r-bad-1", "data:text/html,boom", "Data Read", "Note", "2026-11-22T01:00:00+00:00", "Guardian", "free"),
                Read("r-bad-2", "http://[bad", "IPv6 Read", "Note 2", "2026-11-22T01:00:00+00:00", "Guardian", "free"),
            ],
        )

        # Entry HTML & text must never crash or emit unsafe URLs
        html = syndication._entry_html(malicious)
        self.assertNotIn("javascript:", html.lower())
        self.assertNotIn("data:text/html", html.lower())
        self.assertNotIn("http://[bad", html)
        self.assertNotIn("<a href=", html)
        self.assertIn("JS Lead &lt;script&gt;x&lt;/script&gt;", html)
        self.assertIn("Data Story", html)
        self.assertIn("Broken IPv6 Story", html)
        self.assertIn("JS Line", html)
        self.assertIn("IPv6 Line", html)
        self.assertIn("Data Read", html)
        self.assertIn("IPv6 Read", html)

        text = syndication._entry_text(malicious)
        self.assertNotIn("javascript:", text.lower())
        self.assertNotIn("data:text/html", text.lower())
        self.assertNotIn("http://[bad", text)

        # Unsafe base_url values must never be emitted into Atom <link href> or JSON Feed url fields
        for bad_base in ("javascript:alert(1)", "data:text/html,x", "//evil.example", "http://[bad"):
            atom = syndication.atom_feed([malicious], base_url=bad_base)
            root = ET.fromstring(atom)
            for link in root.findall(".//a:link", ATOM_NS):
                href = link.attrib.get("href", "")
                self.assertTrue(href.startswith("/"), f"unsafe Atom link {href!r} for base {bad_base!r}")
            self.assertNotIn(b"javascript:", atom.lower())
            self.assertNotIn(b"data:text/html", atom.lower())
            self.assertNotIn(b"http://[bad", atom)

            jfeed = json.loads(syndication.json_feed([malicious], base_url=bad_base))
            self.assertEqual(jfeed["home_page_url"], "/")
            self.assertEqual(jfeed["feed_url"], "/feed.json")
            self.assertEqual(jfeed["items"][0]["url"], "/2026-11-22")
            self.assertNotIn("javascript:", jfeed["items"][0]["content_html"].lower())
            self.assertNotIn("data:text/html", jfeed["items"][0]["content_html"].lower())
            self.assertNotIn("http://[bad", jfeed["items"][0]["content_html"])


class StatusAndReadinessPayloadTest(unittest.TestCase):
    def test_status_healthz_and_readyz_payloads(self):
        now = datetime(2026, 11, 22, 8, 30, tzinfo=TZ)
        fresh_ts = (now - timedelta(hours=1, minutes=30)).isoformat()
        state = {
            "last_success": fresh_ts,
            "last_error": "",
            "last_writer": "claude",
            "unlocked_seen": ["uuid-1", "uuid-2"],
        }
        latest = BriefMeta(
            date="2026-11-22",
            issued="2026-11-22T07:00:00+01:00",
            lead_headline="Lead story",
            story_count=5,
            candidates=120,
            writer="claude",
            by_model=True,
        )

        st = syndication.status_payload(state, latest, TZ, now=now)
        self.assertEqual(
            st,
            {
                "date": "2026-11-22",
                "lead": "Lead story",
                "stories": 5,
                "candidates": 120,
                "by_model": True,
                "age_hours": 1.5,
                "ready": True,
            },
        )

        hz = syndication.healthz_payload(state)
        self.assertTrue(hz["ok"])
        self.assertNotIn("unlocked_seen", hz)

        with tempfile.TemporaryDirectory() as tmp:
            pending = Path(tmp) / "pending.json"
            ready, rz = syndication.readyz_payload(state, latest, pending, TZ, now=now)
            self.assertTrue(ready)
            self.assertFalse(rz["degraded"])
            self.assertIsNone(rz["pending_age_minutes"])

            # Naive / malformed timestamps safely return not ready
            self.assertEqual(syndication.parse_freshness("2026-11-22T07:00:00", TZ, now=now), (False, None))
            self.assertEqual(syndication.parse_freshness("not-a-date", TZ, now=now), (False, None))


if __name__ == "__main__":
    unittest.main()
