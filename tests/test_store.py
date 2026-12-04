from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from brief import index as idx_mod
from brief import store as store_mod
from brief.index import BriefIndex, escape_fts_query, slugify
from brief.model import Brief, Line, Read, Story
from brief.store import Store

SAMPLE_PATH = Path(__file__).resolve().parent.parent / "samples" / "sample-brief.json"


def _sample_brief(day: str = "2026-11-22") -> Brief:
    data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    data["date"] = day
    data["issued"] = f"{day}T07:00:00+01:00"
    return Brief.from_dict(data)


def _brief(
    day: str,
    stories: list[Story],
    lines: list[Line] | None = None,
    reads: list[Read] | None = None,
    writer: str = "claude-opus-5-5 (Claude)",
    candidates: int = 25,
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


def _story(
    sid: str,
    headline: str,
    summary: str = "Summary text.",
    weight: int = 4,
    topics: list[str] | None = None,
    place: str = "",
    source: str = "BBC",
    access: str = "free",
    via: str = "",
) -> Story:
    return Story(
        id=sid,
        url=f"https://news.example/{sid}",
        headline=headline,
        summary=summary,
        weight=weight,
        topics=list(topics if topics is not None else ["Energy"]),
        place=place,
        published="2026-11-21T18:00:00+00:00",
        also=[],
        source=source,
        access=access,
        via=via,
    )


class StoreLockingAndResilienceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_concurrent_set_state_never_clobbers_keys(self):
        errors: list[BaseException] = []
        barrier = threading.Barrier(12)

        def worker(i: int) -> None:
            try:
                barrier.wait(timeout=5)
                for j in range(5):
                    self.store.set_state(**{f"k_{i}_{j}": i * 10 + j})
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        state = self.store.state()
        self.assertEqual(len(state), 60)
        for i in range(12):
            for j in range(5):
                self.assertEqual(state[f"k_{i}_{j}"], i * 10 + j)

    def test_concurrent_pending_writes_and_reads_stay_valid(self):
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def writer(i: int) -> None:
            try:
                barrier.wait(timeout=5)
                for j in range(5):
                    self.store.save_pending({"version": 2, "worker": i, "seq": j, "items": [{"id": f"{i}-{j}"}]})
                    got = self.store.load_pending()
                    if got is not None:
                        self.assertEqual(got["version"], 2)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        pending = self.store.load_pending()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["version"], 2)
        self.store.clear_pending()
        self.assertIsNone(self.store.load_pending())

    def test_file_lock_uses_fcntl_flock_when_available(self):
        calls: list[int] = []

        class FakeFcntl:
            LOCK_EX = 2
            LOCK_UN = 8

            @staticmethod
            def flock(_fd: int, op: int) -> None:
                calls.append(op)

        with mock.patch.object(store_mod, "fcntl", FakeFcntl):
            self.store.set_state(last_writer="claude")
            self.store.save_pending({"version": 2, "brief": {}, "items": []})

        self.assertEqual(calls, [FakeFcntl.LOCK_EX, FakeFcntl.LOCK_UN, FakeFcntl.LOCK_EX, FakeFcntl.LOCK_UN])

    def test_corrupt_brief_json_is_logged_and_skipped(self):
        valid = _brief("2026-11-21", [_story("s1", "Valid headline")])
        self.store.save(valid)
        # Write several distinct kinds of corrupt files, including one newer than the valid brief.
        (self.store.briefs / "2026-11-22.json").write_text("{truncated", encoding="utf-8")
        (self.store.briefs / "2026-11-20.json").write_text("[]", encoding="utf-8")
        (self.store.briefs / "2026-11-19.json").write_text("{}", encoding="utf-8")
        (self.store.briefs / "2026-11-18.json").write_bytes(b"\xff\xfe\x00invalid")

        with self.assertLogs("brief.store", level="WARNING") as logs:
            self.assertIsNone(self.store.load("2026-11-22"))
            self.assertIsNone(self.store.load("2026-11-20"))
            self.assertIsNone(self.store.load("2026-11-19"))
            self.assertIsNone(self.store.load("2026-11-18"))
            self.assertEqual(self.store.latest(), valid)
            self.assertEqual(self.store.latest_before("2026-11-23"), valid)
            self.assertEqual(self.store.archive_entries(), [("2026-11-21", "Valid headline", 1)])
        self.assertTrue(any("Skipping corrupt brief" in m for m in logs.output))

    def test_neighbours_uses_precomputed_dates_without_rescanning(self):
        ds = ["2026-11-20", "2026-11-21", "2026-11-22"]
        with mock.patch.object(self.store, "dates", side_effect=AssertionError("should not rescan")):
            self.assertEqual(self.store.neighbours("2026-11-20", dates=ds), (None, "2026-11-21"))
            self.assertEqual(self.store.neighbours("2026-11-21", dates=ds), ("2026-11-20", "2026-11-22"))
            self.assertEqual(self.store.neighbours("2026-11-22", dates=ds), ("2026-11-21", None))
            self.assertEqual(self.store.neighbours("2026-11-21", dates=["2026-11-20", "2026-11-22"]), ("2026-11-20", "2026-11-22"))
            self.assertEqual(self.store.neighbours("2026-11-21", dates=[]), (None, None))

    def test_corrupt_state_and_pending_recover_cleanly(self):
        (self.store.root / "state.json").write_text("{bad", encoding="utf-8")
        self.store.pending_path.write_text("{bad", encoding="utf-8")
        with self.assertLogs("brief.store", level="WARNING"):
            self.assertEqual(self.store.state(), {})
        with self.assertLogs("brief.store", level="WARNING"):
            self.assertIsNone(self.store.load_pending())
        with self.assertLogs("brief.store", level="WARNING"):
            self.store.set_state(last_writer="gemini")
        self.assertEqual(self.store.state(), {"last_writer": "gemini"})
        self.assertTrue((self.store.root / "state.json.corrupt").exists())

    def test_date_validation_rejects_trailing_newline_and_impossible_calendar_dates(self):
        self.assertTrue(store_mod.valid_date("2026-11-22"))
        self.assertTrue(store_mod.valid_date("2024-02-29"))  # leap year
        for bad in ("2026-11-22\n", "2026-02-30", "2025-02-29", "2026-13-01", "2026-00-10", "", "2026-1-1", "../2026-11-22"):
            self.assertFalse(store_mod.valid_date(bad), msg=f"expected invalid: {bad!r}")
        self.assertIsNone(store_mod._DATE.match("2026-11-22\n"))

        with self.assertRaises(ValueError):
            self.store.save(_brief("2026-02-30", [_story("s1", "Bad calendar date")]))
        with self.assertRaises(ValueError):
            self.store.save(_brief("2026-11-22\n", [_story("s1", "Trailing newline")]))

        # Even if a bogus filename exists on disk, load() and dates() reject it.
        (self.store.briefs / "2026-02-30.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(self.store.load("2026-02-30"))
        self.assertIsNone(self.store.load("2026-11-22\n"))
        self.assertNotIn("2026-02-30", self.store.dates())

    def test_atomic_write_helpers_fsync_and_cleanup_on_error(self):
        text_path = self.store.root / "hello.txt"
        bytes_path = self.store.root / "hello.bin"
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        with mock.patch("brief.store.os.fsync", side_effect=spy_fsync):
            store_mod.atomic_write_text(text_path, "café\n")
            store_mod.atomic_write_bytes(bytes_path, b"\x00\x01\x02")

        self.assertEqual(len(fsync_calls), 2)
        self.assertEqual(text_path.read_text(encoding="utf-8"), "café\n")
        self.assertEqual(bytes_path.read_bytes(), b"\x00\x01\x02")

        # Failure during os.replace cleans up temp file and preserves original target.
        with mock.patch("brief.store.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store_mod.atomic_write_text(text_path, "new content")
        self.assertEqual(text_path.read_text(encoding="utf-8"), "café\n")
        self.assertEqual([p.name for p in self.store.root.iterdir() if p.name.startswith(".hello.txt.")], [])

        # A secondary unlink error during cleanup must never mask the primary exception.
        with (
            mock.patch("brief.store.os.replace", side_effect=RuntimeError("primary replace failure")),
            mock.patch.object(Path, "unlink", side_effect=PermissionError("secondary unlink failure")),
        ):
            with self.assertRaisesRegex(RuntimeError, "primary replace failure"):
                store_mod.atomic_write_text(text_path, "ignored")
            with self.assertRaisesRegex(RuntimeError, "primary replace failure"):
                store_mod.atomic_write_bytes(bytes_path, b"ignored")

    def test_clear_pending_compare_and_delete_by_fetch_id(self):
        self.store.save_pending({"version": 2, "fetch_id": "new-id", "brief": {"fetch_id": "new-id"}, "items": []})
        # Stale fetch_id must NOT delete newer pending.json.
        self.store.clear_pending(expected_fetch_id="old-id")
        got = self.store.load_pending()
        self.assertIsNotNone(got)
        self.assertEqual(got["fetch_id"], "new-id")

        # Matching fetch_id deletes pending.json.
        self.store.clear_pending(expected_fetch_id="new-id")
        self.assertIsNone(self.store.load_pending())

        # Also works when fetch_id is only in meta.fetch_id.
        self.store.save_pending({"version": 2, "meta": {"fetch_id": "meta-123"}, "items": []})
        self.store.clear_pending(expected_fetch_id="wrong")
        self.assertIsNotNone(self.store.load_pending())
        self.store.clear_pending(expected_fetch_id="meta-123")
        self.assertIsNone(self.store.load_pending())

    def test_set_state_propagates_transient_oserror_without_clobbering(self):
        self.store.set_state(last_writer="claude", count=3)
        state_path = self.store.root / "state.json"
        original = state_path.read_text(encoding="utf-8")

        real_read_text = Path.read_text

        def flaky_read(self_path: Path, *args, **kwargs):
            if self_path == state_path:
                raise PermissionError("transient EIO")
            return real_read_text(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky_read):
            with self.assertRaises(PermissionError):
                self.store.set_state(extra="should-not-clobber")

        # Existing state.json must remain completely untouched.
        self.assertEqual(state_path.read_text(encoding="utf-8"), original)
        self.assertEqual(self.store.state(), {"last_writer": "claude", "count": 3})


class BriefIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.index: BriefIndex = self.store.index

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_auto_syncs_and_archive_entries_avoid_rereading_json(self):
        self.store.save(_brief("2026-11-21", [_story("a1", "Day one lead")]))
        self.store.save(_brief("2026-11-22", [_story("b1", "Day two lead"), _story("b2", "Second story")]))
        self.assertTrue(self.index.db_path.exists())

        with mock.patch.object(idx_mod, "load_brief_file", side_effect=AssertionError("should not re-read JSON")):
            self.assertEqual(self.index.sync(), 0)
            self.assertEqual(
                self.index.archive_entries(),
                [("2026-11-22", "Day two lead", 2), ("2026-11-21", "Day one lead", 1)],
            )
            self.assertEqual(self.index.dates(), ["2026-11-21", "2026-11-22"])
            meta = self.index.latest_meta()
            self.assertIsNotNone(meta)
            self.assertEqual((meta.date, meta.lead_headline, meta.story_count, meta.by_model), ("2026-11-22", "Day two lead", 2, True))

    def test_incremental_sync_handles_external_add_edit_corrupt_and_delete(self):
        # Drop a brief directly on disk without going through Store.save().
        p1 = self.store.briefs / "2026-11-20.json"
        b1 = _brief("2026-11-20", [_story("x1", "Copper surges in London", topics=["Metals"])])
        p1.write_text(json.dumps(b1.to_dict()), encoding="utf-8")

        self.assertEqual(self.index.sync(), 1)
        self.assertEqual(self.index.sync(), 0)
        self.assertEqual(len(self.index.search("copper")), 1)

        # Modify the file on disk via atomic replace (different content & size).
        b1_mod = _brief("2026-11-20", [_story("x1", "Lithium drops in Shanghai", topics=["Batteries"])])
        store_mod.atomic_write_text(p1, json.dumps(b1_mod.to_dict()))
        st = p1.stat()
        os.utime(p1, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        dst = self.store.briefs.stat()
        os.utime(self.store.briefs, ns=(dst.st_atime_ns, dst.st_mtime_ns + 1_000_000_000))

        self.assertEqual(self.index.sync(), 1)
        self.assertEqual(self.index.search("copper"), [])
        self.assertEqual(len(self.index.search("lithium")), 1)
        self.assertEqual([t.slug for t in self.index.topics()], ["batteries"])

        # Corrupt the file on disk in place: forced sync logs once, removes from index, and does not re-read on next sync.
        p1.write_text("{broken json", encoding="utf-8")
        st = p1.stat()
        os.utime(p1, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        with self.assertLogs("brief.store", level="WARNING"):
            self.assertEqual(self.index.sync(force=True), 1)
        self.assertEqual(self.index.archive_entries(), [])
        with mock.patch.object(idx_mod, "load_brief_file", side_effect=AssertionError("skipped file should not be re-read")):
            self.assertEqual(self.index.sync(force=True), 0)

        # Delete the file on disk -> cleaned up.
        p1.unlink()
        dst = self.store.briefs.stat()
        os.utime(self.store.briefs, ns=(dst.st_atime_ns, dst.st_mtime_ns + 2_000_000_000))
        self.assertEqual(self.index.sync(), 1)
        self.assertEqual(self.index.archive_entries(), [])

    def test_corrupt_sqlite_index_rebuilds_automatically(self):
        self.store.save(_sample_brief("2026-11-22"))
        self.index.db_path.write_bytes(b"definitely not a sqlite database file")

        with self.assertLogs("brief.index", level="WARNING") as logs:
            entries = self.index.archive_entries()
            hits = self.index.search("Nvidia")
        self.assertTrue(any("rebuilding" in m for m in logs.output))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][0], "2026-11-22")
        self.assertEqual(len(hits), 2)  # Nvidia story + Amazon/AWS story mentioning Nvidia

    def test_save_overwriting_same_date_replaces_fts_and_topics(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Old helium story", topics=["Gas"])]))
        self.store.save(_brief("2026-11-22", [_story("s2", "New solar story", topics=["Solar"])]))
        self.assertEqual(self.index.search("helium"), [])
        self.assertEqual(len(self.index.search("solar")), 1)
        self.assertEqual([t.slug for t in self.index.topics()], ["solar"])

    def test_search_covers_stories_lines_reads_sources_phrases_stemming_and_diacritics(self):
        self.store.save(_sample_brief("2026-11-22"))
        self.store.save(
            _brief(
                "2026-11-23",
                [_story("m1", "Tariffs rattle exporters", "Supply chains adapt.", topics=["Trade"], source="FT", access="unlocked", via="FT Edit")],
                lines=[Line("l1", "https://news.example/l1", "Central bank trims rates", "2026-11-23T05:00:00+00:00", source="BBC", access="free")],
                reads=[Read("r1", "https://news.example/r1", "Deep dive on grids", "Why transformers are scarce.", "2026-11-23T04:00:00+00:00", source="Guardian", access="free")],
            )
        )

        # Headline & phrase search
        self.assertTrue(any("COP31" in h.headline for h in self.index.search('"carbon capture"')))
        # Stemming: "tariff" matches "Tariffs" and "tariff"
        self.assertGreaterEqual(len(self.index.search("tariff")), 2)
        # Diacritics: "Culiacan" matches "Culiacán"
        self.assertTrue(any("Sinaloa" in h.headline for h in self.index.search("Culiacan")))
        # Lines & reads
        bayer_hits = self.index.search("Bayer")
        self.assertEqual((len(bayer_hits), bayer_hits[0].kind), (1, "line"))
        read_hits = self.index.search("ProPublica")
        self.assertEqual((len(read_hits), read_hits[0].kind), (1, "read"))
        # Source & unlocked label ("FT Edit", "Guardian")
        self.assertTrue(any(h.label == "FT Edit" for h in self.index.search('"FT Edit"')))
        self.assertTrue(any(h.source == "Guardian" for h in self.index.search("Guardian")))
        # Limit capping
        self.assertEqual(len(self.index.search("FT", limit=2)), 2)

    def test_search_punctuation_and_fts_operators_never_throw(self):
        self.store.save(_sample_brief("2026-11-22"))
        tricky = [
            "",
            "   ",
            "---",
            '"""',
            '"unclosed quote',
            "OR AND NOT NEAR",
            "headline:COP31",
            "foo* bar^ baz(qux)",
            "US-China",
            "S&P 500",
            "C++",
            "$7.5bn",
            "€620bn",
            "'; DROP TABLE briefs; --",
            "((())) ::: ??? !!!",
            "word " * 40,
        ]
        for q in tricky:
            hits = self.index.search(q)
            self.assertIsInstance(hits, list, msg=f"failed for query {q!r}")
        # Ensure US-China still finds the US–China read in sample-brief.json.
        self.assertTrue(any("chip war" in h.headline.lower() for h in self.index.search("US-China")))
        self.assertEqual(escape_fts_query("---"), "")
        self.assertEqual(escape_fts_query('"carbon capture" EU'), '"carbon capture" "EU"')

    def test_topics_normalisation_counts_and_timeline(self):
        self.assertEqual(slugify("US markets"), "us-markets")
        self.assertEqual(slugify("Culiacán"), "culiacan")
        self.assertEqual(slugify("  AI & Chips  "), "ai-chips")
        self.assertEqual(slugify("   "), "")

        self.store.save(_brief("2026-11-20", [_story("a", "First energy piece", weight=3, topics=["energy", "US markets"])]))
        self.store.save(
            _brief(
                "2026-11-22",
                [
                    _story("b", "Second energy piece", weight=5, topics=["Energy"]),
                    _story("c", "Third energy piece", weight=4, topics=["Energy", "US Markets"]),
                ],
            )
        )

        topics = {t.slug: t for t in self.index.topics()}
        self.assertEqual(set(topics), {"energy", "us-markets"})
        self.assertEqual((topics["energy"].name, topics["energy"].count, topics["energy"].first_date, topics["energy"].latest_date),
                         ("Energy", 3, "2026-11-20", "2026-11-22"))
        self.assertEqual((topics["us-markets"].count, topics["us-markets"].latest_date), (2, "2026-11-22"))

        timeline = self.index.topic_timeline("energy")
        self.assertEqual([e.headline for e in timeline], ["Second energy piece", "Third energy piece", "First energy piece"])
        self.assertEqual([e.date for e in timeline], ["2026-11-22", "2026-11-22", "2026-11-20"])
        self.assertEqual(self.index.topic_timeline("US markets")[0].headline, "Third energy piece")
        self.assertEqual(self.index.topic_timeline("nonexistent"), [])

    def test_fallback_empty_brief_metadata(self):
        self.store.save(_brief("2026-11-22", [], writer="", candidates=0))
        self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Nothing new", 0)])
        meta = self.index.latest_meta()
        self.assertIsNotNone(meta)
        self.assertFalse(meta.by_model)


if __name__ == "__main__":
    unittest.main()
