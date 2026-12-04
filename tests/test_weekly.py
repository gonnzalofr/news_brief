from __future__ import annotations

import base64
import gzip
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
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import server, weekly
from brief.model import Also, Brief, Line, Read, Story
from brief.store import Store
from tests.helpers import cfg

TZ = ZoneInfo("Europe/Amsterdam")
SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def _story(
    sid: str,
    url: str,
    headline: str,
    summary: str,
    weight: int,
    topics: list[str],
    place: str,
    published: str,
    source: str = "BBC",
    access: str = "free",
    via: str = "",
    also: list[Also] | None = None,
) -> Story:
    return Story(
        id=sid,
        url=url,
        headline=headline,
        summary=summary,
        weight=weight,
        topics=topics,
        place=place,
        published=published,
        also=also or [],
        source=source,
        access=access,
        via=via,
    )


def _make_brief(
    day: str,
    stories: list[Story],
    reads: list[Read] | None = None,
    lines: list[Line] | None = None,
    candidates: int = 50,
    writer: str = "claude-opus-5-5 (Claude)",
) -> Brief:
    return Brief(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=candidates,
        stories=stories,
        lines=lines or [],
        reads=reads or [],
        writer=writer,
        failures=[],
    )


def _seed_multi_week(store: Store) -> None:
    """Seed two ISO weeks: 2026-W46 (9-15 Nov) and 2026-W47 (16-22 Nov)."""
    # Week 46: 2026-11-12 (Thu)
    store.save(
        _make_brief(
            "2026-11-12",
            stories=[
                _story(
                    "w46-1",
                    "https://www.bbc.co.uk/news/w46-trade",
                    "G20 ministers open trade talks",
                    "Ministers gathered to discuss tariff reductions.",
                    weight=4,
                    topics=["Trade", "EU"],
                    place="Geneva",
                    published="2026-11-12T05:00:00+00:00",
                    source="BBC",
                )
            ],
            reads=[
                Read(
                    "r-w46-1",
                    "https://www.theguardian.com/long-read/w46",
                    "Inside the global tariff shift",
                    "Explains how supply chains adapted.",
                    "2026-11-11T14:00:00+00:00",
                    source="Guardian",
                    access="free",
                )
            ],
            candidates=60,
        )
    )

    # Week 47: Monday 2026-11-16
    store.save(
        _make_brief(
            "2026-11-16",
            stories=[
                _story(
                    "w47-grid",
                    "https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                    "European grid pact enters first phase",
                    "Member states signed off on cross-border interconnectors.",
                    weight=4,
                    topics=["Energy", "EU"],
                    place="Brussels",
                    published="2026-11-16T05:00:00+00:00",
                    source="FT",
                    access="unlocked",
                    via="FT Edit",
                    also=[Also("https://www.dw.com/en/grid-pact", "DW", "free")],
                ),
                _story(
                    "w47-minor-mon",
                    "https://www.dw.com/en/rail-strike",
                    "Regional rail talks resume",
                    "Unions and operators returned to mediation.",
                    weight=3,
                    topics=["Transport"],
                    place="Berlin",
                    published="2026-11-16T04:00:00+00:00",
                    source="DW",
                ),
            ],
            reads=[
                Read(
                    "r-shared",
                    "https://www.theguardian.com/essay/europe-grids/?utm_source=rss",
                    "Why Europe's power grids need rewiring",
                    "A deep look at grid bottlenecks.",
                    "2026-11-16T03:00:00+00:00",
                    source="Guardian",
                    access="free",
                ),
                Read(
                    "r-mon-only",
                    "https://www.ft.com/content/22222222-2222-2222-2222-222222222222",
                    "The quiet return of industrial policy",
                    "Argues state investment is reshaping manufacturing.",
                    "2026-11-15T20:00:00+00:00",
                    source="FT",
                    access="unlocked",
                    via="FT Edit",
                ),
            ],
            candidates=80,
        )
    )

    # Week 47: Wednesday 2026-11-18
    store.save(
        _make_brief(
            "2026-11-18",
            stories=[
                # Duplicate of w47-grid by canonical URL (with FT tracking param) upgraded to weight 5!
                _story(
                    "w47-grid-reprint",
                    "https://www.ft.com/content/11111111-1111-1111-1111-111111111111?syn-25=1",
                    "European grid pact backed by all 27 capitals",
                    "Every EU capital ratified the final financing terms.",
                    weight=5,
                    topics=["Energy", "EU"],
                    place="Brussels",
                    published="2026-11-18T05:30:00+00:00",
                    source="FT",
                    access="unlocked",
                    via="FT Edit",
                ),
                _story(
                    "w47-markets",
                    "https://www.cnbc.com/2026/11/18/chip-selloff",
                    "US chip stocks slide on export curb review",
                    "Semiconductor shares dropped after Washington signalled tighter licensing.",
                    weight=4,
                    topics=["US markets", "AI"],
                    place="Washington",
                    published="2026-11-18T04:15:00+00:00",
                    source="CNBC",
                ),
                _story(
                    "w47-energy-mid",
                    "https://www.bbc.co.uk/news/oil-output",
                    "Oil producers weigh winter output ceiling",
                    "Delegates discussed extending curbs into early next year.",
                    weight=3,
                    topics=["Energy", "Oil"],
                    place="Vienna",
                    published="2026-11-18T03:00:00+00:00",
                    source="BBC",
                ),
            ],
            reads=[
                # Duplicate read by canonical URL with empty note (should keep Monday's note!)
                Read(
                    "r-shared-dup",
                    "https://www.theguardian.com/essay/europe-grids",
                    "Why Europe's power grids need rewiring",
                    "",
                    "2026-11-18T02:00:00+00:00",
                    source="Guardian",
                    access="free",
                ),
            ],
            candidates=95,
        )
    )

    # Week 47: Sunday 2026-11-22
    store.save(
        _make_brief(
            "2026-11-22",
            stories=[
                _story(
                    "w47-cop",
                    "https://www.bbc.co.uk/news/cop31-deadlock",
                    "EU raises the prospect of ‘no deal’ at COP31",
                    "Negotiators clashed over fossil fuel phase-out language on the final day.",
                    weight=5,
                    topics=["Climate", "EU", "Energy"],
                    place="Brussels",
                    published="2026-11-22T06:00:00+00:00",
                    source="BBC",
                    also=[
                        Also("https://www.theguardian.com/env/cop31", "Guardian", "free"),
                        Also("https://www.ft.com/content/99999999-9999-9999-9999-999999999999", "FT", "paywalled"),
                    ],
                ),
                # Duplicate of w47-markets by exact ID (lower weight 3 -> must NOT shadow Wednesday's weight 4)
                _story(
                    "w47-markets",
                    "https://www.cnbc.com/2026/11/18/chip-selloff",
                    "US chip stocks slide on export curb review",
                    "Older follow-up note.",
                    weight=3,
                    topics=["US markets", "AI"],
                    place="Washington",
                    published="2026-11-22T02:00:00+00:00",
                    source="CNBC",
                ),
                _story(
                    "w47-sec",
                    "https://www.theguardian.com/tech/ai-audit",
                    "Regulators open joint inquiry into frontier AI safety",
                    "Watchdogs in London and Brussels asked labs for evaluation records.",
                    weight=4,
                    topics=["AI", "EU"],
                    place="London",
                    published="2026-11-22T04:45:00+00:00",
                    source="Guardian",
                ),
            ],
            reads=[
                Read(
                    "r-sun",
                    "https://www.theguardian.com/long-read/ai-power",
                    "How data centres are reshaping electricity demand",
                    "Traces new nuclear and grid contracts across Europe.",
                    "2026-11-21T16:00:00+00:00",
                    source="Guardian",
                    access="free",
                ),
            ],
            candidates=110,
        )
    )


class WeeklyCalendarTest(unittest.TestCase):
    def test_parse_week_valid_and_cross_year_bounds(self):
        self.assertEqual(weekly.parse_week("2026-W47"), (date(2026, 11, 16), date(2026, 11, 22)))
        self.assertEqual(weekly.parse_week("2026-W01"), (date(2025, 12, 29), date(2026, 1, 4)))
        self.assertEqual(weekly.parse_week("2026-W53"), (date(2026, 12, 28), date(2027, 1, 3)))
        self.assertEqual(weekly.iso_week_for_date(date(2025, 12, 29)), "2026-W01")
        self.assertEqual(weekly.iso_week_for_date(date(2027, 1, 3)), "2026-W53")

    def test_parse_week_rejects_malformed_and_nonexistent_weeks(self):
        for bad in (
            "",
            "latest",
            "2025-W53",  # 2025 has only 52 ISO weeks
            "2026-W00",
            "2026-W54",
            "2026-w47",
            "2026-W7",
            "2026-11-22",
            "2026-W47\n",
            "2026-W47/extra",
            "../2026-W47",
            "٢٠٢٦-W٤٧",  # Unicode Arabic-Indic digits
        ):
            self.assertIsNone(weekly.parse_week(bad), bad)

    def test_current_week_respects_timezone(self):
        # 2026-11-22 23:30 UTC is Sunday W47 in UTC, but Monday 2026-11-23 00:30 W48 in Europe/Amsterdam.
        instant = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
        self.assertEqual(weekly.current_week(ZoneInfo("UTC"), now=instant), "2026-W47")
        self.assertEqual(weekly.current_week(TZ, now=instant), "2026-W48")

    def test_naive_datetime_interpreted_in_target_timezone_not_system_local(self):
        # Monday 00:15 naive should stay Monday (2026-W48) in ANY target timezone, never shifted by host TZ.
        naive_monday = datetime(2026, 11, 23, 0, 15)
        self.assertEqual(weekly.current_week(ZoneInfo("Pacific/Kiritimati"), now=naive_monday), "2026-W48")
        self.assertEqual(weekly.current_week(ZoneInfo("Pacific/Honolulu"), now=naive_monday), "2026-W48")
        self.assertEqual(weekly.current_week(ZoneInfo("UTC"), now=naive_monday), "2026-W48")


class WeeklyCompileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_multi_day_compilation_dedupe_ranking_and_reading_room(self):
        _seed_multi_week(self.store)
        self.assertEqual(weekly.available_weeks(self.store), ["2026-W46", "2026-W47"])

        ed = weekly.compile_week(self.store, "2026-W47")
        self.assertIsNotNone(ed)
        assert ed is not None
        self.assertEqual((ed.week, ed.start_date, ed.end_date), ("2026-W47", "2026-11-16", "2026-11-22"))
        self.assertEqual(ed.days, ["2026-11-16", "2026-11-18", "2026-11-22"])
        self.assertEqual((ed.brief_count, ed.candidates), (3, 285))
        # 6 unique stories (w47-grid + w47-grid-reprint deduped by URL; w47-markets deduped by ID).
        self.assertEqual(ed.total_stories, 6)

        # Top developments: strictly weight 4-5, sorted by weight desc then recency desc.
        self.assertEqual(
            [(s.id, s.weight, s.brief_date) for s in ed.top_stories],
            [
                ("w47-cop", 5, "2026-11-22"),
                ("w47-grid-reprint", 5, "2026-11-18"),
                ("w47-sec", 4, "2026-11-22"),
                ("w47-markets", 4, "2026-11-18"),
            ],
        )
        # Paywalled `also` entry on w47-cop is stripped; free Guardian link kept.
        self.assertEqual([a.source for a in ed.top_stories[0].also], ["Guardian"])

        # Threads: topics ranked by count, days, max_weight, latest_date, slug; linked to /topic/<slug>.
        topic_map = {t.slug: t for t in ed.topics}
        self.assertEqual([t.slug for t in ed.topics[:3]], ["energy", "eu", "ai"])
        self.assertEqual((topic_map["eu"].count, topic_map["eu"].days, topic_map["eu"].href), (3, 2, "/topic/eu"))
        self.assertEqual((topic_map["energy"].count, topic_map["energy"].days, topic_map["energy"].href), (3, 2, "/topic/energy"))
        self.assertEqual((topic_map["ai"].count, topic_map["ai"].days), (2, 2))
        self.assertEqual(topic_map["us-markets"].href, "/topic/us-markets")

        # Threads: places ranked by count, days.
        self.assertEqual(ed.places[0].name, "Brussels")
        self.assertEqual((ed.places[0].count, ed.places[0].days, ed.places[0].href), (2, 2, "/search?q=Brussels"))

        # Weekend Reading Room: consolidated & deduped across the week, newest first, preserving non-empty note.
        self.assertEqual([r.url for r in ed.reads], [
            "https://www.theguardian.com/long-read/ai-power",
            "https://www.theguardian.com/essay/europe-grids",
            "https://www.ft.com/content/22222222-2222-2222-2222-222222222222",
        ])
        self.assertEqual(ed.reads[1].note, "A deep look at grid bottlenecks.")
        self.assertIsNone(ed.narrative)

    def test_cross_year_week_compilation(self):
        self.store.save(
            _make_brief(
                "2025-12-29",
                stories=[
                    _story("ny-1", "https://news.example/ny-1", "Year-end accord", "Signed late Dec.", 5, ["Trade"], "Paris", "2025-12-29T05:00:00+00:00")
                ],
            )
        )
        self.store.save(
            _make_brief(
                "2026-01-02",
                stories=[
                    _story("ny-2", "https://news.example/ny-2", "New year budget", "Passed on 2 Jan.", 4, ["Trade"], "Paris", "2026-01-02T05:00:00+00:00")
                ],
            )
        )
        self.assertEqual(weekly.available_weeks(self.store), ["2026-W01"])
        ed = weekly.compile_week(self.store, "2026-W01")
        self.assertIsNotNone(ed)
        assert ed is not None
        self.assertEqual((ed.start_date, ed.end_date, ed.days), ("2025-12-29", "2026-01-04", ["2025-12-29", "2026-01-02"]))
        html = weekly.render_weekly_page(ed, TZ)
        self.assertIn("29 Dec 2025", html)
        self.assertIn("4 Jan 2026", html)

    def test_quiet_week_without_high_weight_and_paywalled_filtering(self):
        self.store.save(
            _make_brief(
                "2026-11-17",
                stories=[
                    _story("low-1", "https://news.example/low", "Quiet day", "Low weight.", 2, ["Culture"], "Rome", "2026-11-17T05:00:00+00:00"),
                    _story("pw-1", "https://www.ft.com/content/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "Paywalled item", "Should stay hidden.", 5, ["Finance"], "London", "2026-11-17T06:00:00+00:00", source="FT", access="paywalled"),
                ],
                reads=[
                    Read("r-pw", "https://www.ft.com/content/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "Locked read", "Hidden", "2026-11-17T04:00:00+00:00", source="FT", access="paywalled"),
                ],
            )
        )
        ed = weekly.compile_week(self.store, "2026-W47")
        self.assertIsNotNone(ed)
        assert ed is not None
        self.assertEqual(ed.top_stories, [])
        self.assertEqual(ed.total_stories, 1)
        self.assertEqual(ed.reads, [])
        html = weekly.render_weekly_page(ed, TZ)
        self.assertIn("No weight 4–5 developments this week.", html)
        self.assertNotIn("Paywalled item", html)
        self.assertNotIn("Locked read", html)

    def test_corrupt_daily_brief_and_corrupt_narrative_are_skipped_safely(self):
        _seed_multi_week(self.store)
        (self.store.briefs / "2026-11-19.json").write_text("{corrupt!", encoding="utf-8")
        wdir = self.store.root / "weekly"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "2026-W47.json").write_text("{broken-narrative", encoding="utf-8")

        with self.assertLogs("brief", level="WARNING"):
            ed = weekly.compile_week(self.store, "2026-W47")
        self.assertIsNotNone(ed)
        assert ed is not None
        self.assertEqual(ed.days, ["2026-11-16", "2026-11-18", "2026-11-22"])
        self.assertIsNone(ed.narrative)

    def test_compile_week_o7_probing_date_normalisation_and_merged_also_links(self):
        _seed_multi_week(self.store)
        # Drop a brief on Thursday 2026-11-19 whose internal date field is malformed, plus a duplicate story with extra readable/paywalled `also`.
        bad_date_brief = _make_brief(
            "not-a-valid-date",
            stories=[
                _story(
                    "w47-grid-thu",
                    "https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                    "Grid pact follow-up",
                    "Lower-weight duplicate.",
                    weight=3,
                    topics=["Energy"],
                    place="Brussels",
                    published="2026-11-19T05:00:00+00:00",
                    source="FT",
                    access="unlocked",
                    via="FT Edit",
                    also=[
                        Also("https://www.dw.com/en/grid-pact/?utm_source=rss", "DW", "free"),  # dup of Monday's DW link
                        Also("https://www.bbc.co.uk/news/grid-pact", "BBC", "free"),
                        Also("https://www.ft.com/content/paid-only", "FT", "paywalled"),
                    ],
                )
            ],
        )
        (self.store.briefs / "2026-11-19.json").write_text(json.dumps(bad_date_brief.to_dict()), encoding="utf-8")

        # compile_week MUST probe only the 7 ISO dates via store.load(), never scanning store.dates().
        with mock.patch.object(self.store, "dates", side_effect=AssertionError("must not scan full archive")):
            ed = weekly.compile_week(self.store, "2026-W47")
        self.assertIsNotNone(ed)
        assert ed is not None
        self.assertIn("2026-11-19", ed.days)

        # Winning w47-grid-reprint (weight 5) merged unique readable `also` links from Monday (DW) and Thursday (BBC), skipping paywalled FT.
        grid = next(s for s in ed.top_stories if s.id == "w47-grid-reprint")
        self.assertEqual([a.source for a in grid.also], ["DW", "BBC"])


class WeeklyExternalCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(self.tmp.name, BRIEF_URL="https://brief.example")
        self.store = Store(self.cfg.data_dir)
        self.env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.tmp.name, "TZ": "Europe/Amsterdam", "BRIEF_URL": "https://brief.example"},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _valid_answer(self) -> dict:
        return {
            "headline": "Europe's energy diplomacy collides with chip curbs",
            "standfirst": "A week defined by climate brinkmanship, grid agreements and semiconductor controls.",
            "paragraphs": [
                "European governments spent the week balancing domestic grid financing with tense climate diplomacy at COP31.",
                "Meanwhile, Washington's review of semiconductor export rules rippled through markets as regulators opened AI safety inquiries.",
            ],
            "themes": [
                {
                    "heading": "Energy & climate",
                    "summary": "Brussels rallied capitals behind cross-border grids even as global climate talks edged toward deadlock.",
                    "story_ids": ["w47-cop", "w47-grid-reprint"],
                },
                {
                    "heading": "AI and chips",
                    "summary": "Export curbs and joint safety audits signalled closer scrutiny of frontier technology.",
                    "story_ids": ["w47-markets", "w47-sec"],
                },
            ],
            "watching": [
                "Whether COP31 negotiators salvage a final text after the weekend deadlock.",
                "How chipmakers respond to tighter US licensing rules.",
            ],
        }

    def test_fetch_weekly_and_ingest_weekly_end_to_end(self):
        # Empty store -> exit 1
        code, _, err = self.run_cli("fetch-weekly")
        self.assertEqual(code, 1)
        self.assertIn("No daily briefs", err)

        _seed_multi_week(self.store)

        # Fetch latest week via CLI
        code, out, _ = self.run_cli("fetch-weekly")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["week"]["week"], "2026-W47")
        self.assertEqual(len(payload["fetch_id"]), 12)
        self.assertEqual(payload["instructions"]["system"], weekly.WEEKLY_SYSTEM)
        self.assertEqual(payload["instructions"]["schema"], weekly.WEEKLY_SCHEMA)
        self.assertEqual(len(payload["stories"]), 6)
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())
        self.assertFalse((Path(self.tmp.name) / "pending.json").exists())

        # Dry-run validates without writing weekly/<week>.json or deleting weekly-pending.json
        fenced = "```json\n" + json.dumps(self._valid_answer()) + "\n```"
        code, out, _ = self.run_cli(
            "ingest-weekly", "--model", "claude", "--fetch-id", payload["fetch_id"], "--dry-run", stdin=fenced
        )
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual((summary["ok"], summary["dry_run"], summary["week"], summary["writer"]), (True, True, "2026-W47", "claude"))
        self.assertFalse((Path(self.tmp.name) / "weekly" / "2026-W47.json").exists())
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())

        # Real ingest saves DATA_DIR/weekly/2026-W47.json and clears weekly-pending.json
        code, out, _ = self.run_cli(
            "ingest-weekly", "--model", "claude", "--fetch-id", payload["fetch_id"], stdin=fenced
        )
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual(summary["ok"], True)
        self.assertEqual(summary["week"], "2026-W47")
        self.assertEqual(summary["paragraphs"], 2)
        self.assertEqual(summary["themes"], 2)
        self.assertEqual(summary["watching"], 2)
        self.assertEqual(summary["page"], "https://brief.example/weekly/2026-W47")
        self.assertTrue((Path(self.tmp.name) / "weekly" / "2026-W47.json").exists())
        self.assertFalse((Path(self.tmp.name) / "weekly-pending.json").exists())

        # --skip-if-exists skips cleanly once narrative is present
        code, out, _ = self.run_cli("fetch-weekly", "--week", "2026-W47", "--skip-if-exists")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"skipped": True, "week": "2026-W47"})
        self.assertFalse((Path(self.tmp.name) / "weekly-pending.json").exists())

    def test_fetch_to_file_and_ingest_from_file(self):
        _seed_multi_week(self.store)
        fetch_path = Path(self.tmp.name) / "weekly-fetch.json"
        code, out, _ = self.run_cli("fetch-weekly", "--week", "2026-W47", "--output", str(fetch_path))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(json.loads(fetch_path.read_text(encoding="utf-8"))["week"]["week"], "2026-W47")

        ans_path = Path(self.tmp.name) / "weekly-answer.json"
        ans_path.write_text(json.dumps(self._valid_answer()), encoding="utf-8")
        code, out, _ = self.run_cli("ingest-weekly", "--input", str(ans_path), "--model", "orca")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["writer"], "orca")

    def test_ingest_weekly_validation_errors_and_fetch_id_mismatch(self):
        _seed_multi_week(self.store)

        # Without fetch-weekly -> exit 1
        code, out, err = self.run_cli("ingest-weekly", stdin="{}")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("fetch-weekly", err)

        _, out1, _ = self.run_cli("fetch-weekly", "--week", "2026-W47")
        fid1 = json.loads(out1)["fetch_id"]
        _, out2, _ = self.run_cli("fetch-weekly", "--week", "2026-W47")
        fid2 = json.loads(out2)["fetch_id"]
        self.assertNotEqual(fid1, fid2)

        # Stale fetch-id -> exit 2, pending preserved
        code, out, err = self.run_cli("ingest-weekly", "--fetch-id", fid1, stdin=json.dumps(self._valid_answer()))
        self.assertEqual(code, 2)
        self.assertIn("fetch_id mismatch", err)
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())

        # Invalid schema & unknown/duplicate story_ids -> exit 2, pending preserved
        bad = {
            "headline": " ",
            "standfirst": "Valid standfirst.",
            "paragraphs": [],
            "themes": [
                {
                    "heading": "Energy",
                    "summary": "Summary.",
                    "story_ids": ["w47-cop", "does-not-exist", "w47-cop"],
                    "extra_key": 1,
                }
            ],
            "watching": [""],
            "bonus": True,
        }
        code, out, err = self.run_cli("ingest-weekly", "--fetch-id", fid2, stdin=json.dumps(bad))
        self.assertEqual(code, 2)
        resp = json.loads(out)
        self.assertFalse(resp["ok"])
        errs = resp["errors"]
        self.assertTrue(any("unknown top-level key 'bonus'" in e for e in errs))
        self.assertTrue(any("headline is empty" in e for e in errs))
        self.assertTrue(any("paragraphs must hold 1 to 8" in e for e in errs))
        self.assertTrue(any("not the id of any story" in e for e in errs))
        self.assertTrue(any("is repeated" in e for e in errs))
        self.assertTrue(any("watching[0] is empty" in e for e in errs))
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())
        self.assertFalse((Path(self.tmp.name) / "weekly" / "2026-W47.json").exists())

    def test_ingest_weekly_rejects_week_mismatch_without_misfiling(self):
        _seed_multi_week(self.store)
        code, out, _ = self.run_cli("fetch-weekly", "--week", "2026-W47")
        self.assertEqual(code, 0)
        fid = json.loads(out)["fetch_id"]

        # Passing --week 2026-W46 when pending is 2026-W47 must fail cleanly (exit 2) without writing either week.
        code, out_err, err = self.run_cli(
            "ingest-weekly", "--week", "2026-W46", "--fetch-id", fid, stdin=json.dumps(self._valid_answer())
        )
        self.assertEqual(code, 2)
        self.assertIn("week mismatch", err.lower())
        self.assertFalse(json.loads(out_err)["ok"])
        self.assertFalse((Path(self.tmp.name) / "weekly" / "2026-W46.json").exists())
        self.assertFalse((Path(self.tmp.name) / "weekly" / "2026-W47.json").exists())
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())

    def test_weekly_caps_compare_and_delete_fsync_and_naive_fetch_now(self):
        _seed_multi_week(self.store)
        naive_sun = datetime(2026, 11, 22, 9, 0)
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=spy_fsync):
            fetched = weekly.fetch_weekly(self.cfg, self.store, week="2026-W47", now=naive_sun)
        self.assertGreaterEqual(len(fsync_calls), 1)
        self.assertTrue(fetched["week"]["fetched"].startswith("2026-11-22T09:00:00"))

        # Compare-and-delete clear_pending_weekly preserves pending on wrong fetch_id.
        weekly.clear_pending_weekly(self.store, expected_fetch_id="wrong-id")
        self.assertTrue((Path(self.tmp.name) / "weekly-pending.json").exists())

        # Oversized fields rejected by weekly_problems().
        oversized = self._valid_answer()
        oversized["headline"] = "H" * (weekly.MAX_HEADLINE_CHARS + 5)
        oversized["paragraphs"] = ["P" * (weekly.MAX_PARAGRAPH_CHARS + 5)]
        oversized["themes"][0]["heading"] = "T" * (weekly.MAX_THEME_HEADING_CHARS + 5)
        oversized["watching"] = ["W" * (weekly.MAX_WATCHING_CHARS + 5)]
        probs = weekly.weekly_problems(oversized, {"w47-cop", "w47-grid-reprint", "w47-markets", "w47-sec"})
        self.assertTrue(any("headline" in p for p in probs))
        self.assertTrue(any("paragraphs[0]" in p for p in probs))
        self.assertTrue(any("themes[0].heading" in p for p in probs))
        self.assertTrue(any("watching[0]" in p for p in probs))

        # WeeklyNarrative.from_dict() enforces MAX_PARAGRAPHS / MAX_THEMES / MAX_WATCHING.
        with self.assertRaises(ValueError):
            weekly.WeeklyNarrative.from_dict({
                "week": "2026-W47",
                "headline": "Valid",
                "standfirst": "Valid",
                "paragraphs": ["p"] * (weekly.MAX_PARAGRAPHS + 1),
                "themes": [],
                "watching": [],
            })
        with self.assertRaises(ValueError):
            weekly.WeeklyNarrative.from_dict({
                "week": "2026-W47",
                "headline": "Valid",
                "standfirst": "Valid",
                "paragraphs": ["p"],
                "themes": [{"heading": "h", "summary": "s", "story_ids": []}] * (weekly.MAX_THEMES + 1),
                "watching": [],
            })
        with self.assertRaises(ValueError):
            weekly.WeeklyNarrative.from_dict({
                "week": "2026-W47",
                "headline": "Valid",
                "standfirst": "Valid",
                "paragraphs": ["p"],
                "themes": [],
                "watching": ["w"] * (weekly.MAX_WATCHING + 1),
            })

        # ingest_weekly enforces MAX_INGEST_BYTES cap.
        huge = " " * (weekly.MAX_INGEST_BYTES + 10)
        with self.assertRaises(weekly.InvalidWeekly):
            weekly.ingest_weekly(self.cfg, self.store, huge, fetch_id=fetched["fetch_id"])

        # Matching fetch_id clears pending cleanly.
        weekly.clear_pending_weekly(self.store, expected_fetch_id=fetched["fetch_id"])
        self.assertFalse((Path(self.tmp.name) / "weekly-pending.json").exists())

        # Non-UTF-8 --input file returns exit 1 cleanly instead of raising UnicodeDecodeError.
        bad_utf8 = Path(self.tmp.name) / "bad-utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\x80\x81")
        code, out, err = self.run_cli("ingest-weekly", "--input", str(bad_utf8))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("Can't read", err)


class WeeklyRenderSecurityTest(unittest.TestCase):
    def test_xss_escaping_and_safe_url_blocking_in_weekly_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.save(
                _make_brief(
                    "2026-11-22",
                    stories=[
                        _story(
                            "xss-1",
                            "javascript:alert('story')",
                            "Headline <script>alert(1)</script>",
                            "Summary <b>bold</b>",
                            weight=5,
                            topics=["Security <img src=x>"],
                            place="London <svg>",
                            published="2026-11-22T05:00:00+00:00",
                            source="BBC",
                            also=[
                                Also("javascript:alert('also')", "BadSource", "free"),
                                Also("https://www.dw.com/en/safe", "DW", "free"),
                            ],
                        )
                    ],
                    reads=[
                        Read(
                            "r-xss",
                            "data:text/html,<script>alert(2)</script>",
                            "Read <script>bad</script>",
                            "Note <i>italic</i>",
                            "2026-11-21T10:00:00+00:00",
                            source="Guardian",
                            access="free",
                        )
                    ],
                )
            )
            weekly.save_narrative(
                store,
                weekly.WeeklyNarrative(
                    week="2026-W47",
                    start_date="2026-11-16",
                    end_date="2026-11-22",
                    issued="2026-11-22T08:00:00+01:00",
                    writer="editor <script>",
                    headline="Essay <script>boom</script>",
                    standfirst="Dek <b>test</b>",
                    paragraphs=("Para <img onerror=alert(1)>",),
                    themes=(weekly.NarrativeTheme("Theme <em>1</em>", "Summary <script>", ("xss-1", "unknown-id")),),
                    watching=("Watch <script>next</script>",),
                ),
            )
            ed = weekly.compile_week(store, "2026-W47")
            assert ed is not None
            html = weekly.render_weekly_page(ed, TZ, tweaks=True)

            self.assertNotIn("javascript:", html.lower())
            self.assertNotIn("data:text/html", html.lower())
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertNotIn("<script>boom</script>", html)
            self.assertIn("Headline &lt;script&gt;alert(1)&lt;/script&gt;", html)
            self.assertIn("Essay &lt;script&gt;boom&lt;/script&gt;", html)
            self.assertIn("Watch &lt;script&gt;next&lt;/script&gt;", html)
            self.assertIn('href="https://www.dw.com/en/safe"', html)
            self.assertNotIn("BadSource", html)
            self.assertIn("@media print", html)
            self.assertIn('class="tw"', html)


class WeeklyServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(
            self.tmp.name,
            HOST="127.0.0.1",
            PORT="0",
            BRIEF_MODE="external",
            BRIEF_URL="https://brief.example",
        )
        self.store = Store(self.cfg.data_dir)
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

    def test_empty_store_weekly_routes_and_proxy_proof(self):
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            status, headers, body = self.request("GET", "/weekly")
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers["Content-Type"])
            self.assertIn("The Week in Brief", body.decode("utf-8"))
            self.assertIn("No weekly edition yet", body.decode("utf-8"))

            status, headers, body = self.request("GET", "/api/weekly/latest.json")
            self.assertEqual((status, headers["Content-Type"]), (404, "application/json"))
            self.assertIn("error", json.loads(body))

            self.assertEqual(self.request("GET", "/weekly/2026-W47")[0], 404)
            self.assertEqual(self.request("GET", "/api/weekly/2026-W47.json")[0], 404)

    def test_weekly_html_api_navigation_narrative_overlay_and_csp(self):
        _seed_multi_week(self.store)

        # /weekly renders latest ISO week (2026-W47) with prev-week nav, <time datetime>, topic links, reading room
        status, headers, body = self.request("GET", "/weekly")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("The Week in Brief", html)
        self.assertIn("Week 47 · 2026", html)
        self.assertIn("EU raises the prospect", html)
        self.assertIn("European grid pact backed by all 27 capitals", html)
        self.assertIn('href="/topic/eu"', html)
        self.assertIn('href="/topic/energy"', html)
        self.assertIn('href="/topic/us-markets"', html)
        self.assertIn("Weekend reading room", html)
        self.assertIn("How data centres are reshaping electricity demand", html)
        self.assertIn('href="/weekly/2026-W46"', html)
        self.assertIn("Compiled automatically from the week’s briefs.", html)
        self.assertGreaterEqual(len(re.findall(r'<time[^>]*datetime="[^"]+"', html)), 6)

        # Strict SHA-256 CSP matches every inline script on /weekly
        csp = headers["Content-Security-Policy"]
        m = re.search(r"script-src\s+([^;]+)", csp)
        self.assertIsNotNone(m)
        script_src = m.group(1)
        self.assertNotIn("'unsafe-inline'", script_src)
        scripts = SCRIPT_RE.findall(html)
        self.assertEqual(len(scripts), 2)  # THEME_EARLY + THEME_SWITCH only
        for script_body in scripts:
            expected = "'sha256-" + base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii") + "'"
            self.assertIn(expected, script_src)

        # Previous week /weekly/2026-W46 links forward to /weekly/2026-W47
        status, _, body46 = self.request("GET", "/weekly/2026-W46")
        self.assertEqual(status, 200)
        html46 = body46.decode("utf-8")
        self.assertIn("G20 ministers open trade talks", html46)
        self.assertIn('href="/weekly/2026-W47"', html46)
        self.assertNotIn('href="/weekly/2026-W45"', html46)

        # /api/weekly/latest.json and /api/weekly/2026-W47.json match and have has_narrative=False
        status, headers, body_latest = self.request("GET", "/api/weekly/latest.json")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        latest_json = json.loads(body_latest)
        status, _, body_w47 = self.request("GET", "/api/weekly/2026-W47.json")
        self.assertEqual(status, 200)
        self.assertEqual(latest_json, json.loads(body_w47))
        self.assertEqual(latest_json["week"], "2026-W47")
        self.assertEqual(latest_json["prev_week"], "2026-W46")
        self.assertIsNone(latest_json["next_week"])
        self.assertEqual(latest_json["page"], "https://brief.example/weekly/2026-W47")
        self.assertFalse(latest_json["has_narrative"])
        self.assertIsNone(latest_json["narrative"])
        self.assertEqual(len(latest_json["top_developments"]), 4)
        self.assertEqual(len(latest_json["reading_room"]), 3)

        # Overlay a Sunday narrative via fetch_weekly + ingest_weekly
        fetched = weekly.fetch_weekly(self.cfg, self.store, week="2026-W47")
        narrative_answer = {
            "headline": "A decisive week for European energy and tech oversight",
            "standfirst": "Capitals backed power grids while climate talks faltered.",
            "paragraphs": ["First paragraph of the Sunday editorial synthesis.", "Second paragraph tying threads together."],
            "themes": [{"heading": "Power and policy", "summary": "Grids and climate dominated.", "story_ids": ["w47-cop"]}],
            "watching": ["Next week's emergency climate plenary."],
        }
        weekly.ingest_weekly(self.cfg, self.store, json.dumps(narrative_answer), writer="claude", fetch_id=fetched["fetch_id"])

        # HTML and JSON API now surface the narrative synthesis overlay
        status, _, body_after = self.request("GET", "/weekly/2026-W47")
        self.assertEqual(status, 200)
        html_after = body_after.decode("utf-8")
        self.assertIn("Editorial synthesis", html_after)
        self.assertIn("A decisive week for European energy and tech oversight", html_after)
        self.assertIn("First paragraph of the Sunday editorial synthesis.", html_after)
        self.assertIn("Power and policy", html_after)
        self.assertIn("Next week&#x27;s emergency climate plenary.", html_after)
        self.assertIn("Synthesis written by claude.", html_after)

        status, _, api_after = self.request("GET", "/api/weekly/latest.json")
        self.assertEqual(status, 200)
        api_data = json.loads(api_after)
        self.assertTrue(api_data["has_narrative"])
        self.assertEqual(api_data["narrative"]["writer"], "claude")
        self.assertEqual(api_data["narrative"]["headline"], narrative_answer["headline"])

        # Footer navigation link to /weekly is present across site routes
        for route in ("/", "/archive", "/search", "/topics", "/topic/eu", "/does-not-exist"):
            st, _, b = self.request("GET", route)
            self.assertIn(st, (200, 404), route)
            self.assertIn('href="/weekly"', b.decode("utf-8"), route)

        # ETag / 304 / gzip / HEAD support on /weekly and /api/weekly/latest.json
        st, hdrs, plain = self.request("GET", "/weekly")
        self.assertEqual(st, 200)
        st304, _, b304 = self.request("GET", "/weekly", headers={"If-None-Match": hdrs["ETag"]})
        self.assertEqual((st304, b304), (304, b""))
        stgz, hgz, bgz = self.request("GET", "/weekly", headers={"Accept-Encoding": "gzip"})
        self.assertEqual((stgz, hgz.get("Content-Encoding")), (200, "gzip"))
        self.assertEqual(gzip.decompress(bgz), plain)
        sth, hh, bh = self.request("HEAD", "/api/weekly/latest.json")
        self.assertEqual((sth, bh), (200, b""))
        self.assertGreater(int(hh["Content-Length"]), 0)

    def test_invalid_and_missing_week_routes_return_clean_404(self):
        _seed_multi_week(self.store)

        # Malformed week IDs return 404 without scanning store.dates()
        with mock.patch.object(self.store, "dates", side_effect=AssertionError("invalid week must not scan disk")):
            for bad_html in (
                "/weekly/not-a-week",
                "/weekly/2025-W53",
                "/weekly/2026-W00",
                "/weekly/2026-W54",
                "/weekly/2026-w47",
                "/weekly/2026-W47/extra",
            ):
                st, hdrs, body = self.request("GET", bad_html)
                self.assertEqual(st, 404, bad_html)
                self.assertIn("text/html", hdrs["Content-Type"])
                self.assertIn("Not found", body.decode("utf-8"))

            for bad_api in (
                "/api/weekly/not-a-week.json",
                "/api/weekly/2025-W53.json",
                "/api/weekly/2026-W00.json",
                "/api/weekly/2026-W47/extra.json",
                "/api/weekly",
            ):
                st, hdrs, body = self.request("GET", bad_api)
                self.assertEqual((st, hdrs["Content-Type"]), (404, "application/json"), bad_api)
                self.assertIn("error", json.loads(body))

        # Valid ISO week with no briefs -> clean 404
        st, hdrs, _ = self.request("GET", "/weekly/2020-W01")
        self.assertEqual(st, 404)
        self.assertIn("text/html", hdrs["Content-Type"])

        st, hdrs, body = self.request("GET", "/api/weekly/2020-W01.json")
        self.assertEqual((st, hdrs["Content-Type"]), (404, "application/json"))
        self.assertIn("error", json.loads(body))


if __name__ == "__main__":
    unittest.main()
