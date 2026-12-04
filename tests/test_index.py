from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from brief import index as idx_mod
from brief.index import BriefIndex, slugify
from brief.model import Brief, Line, Read, Story
from brief.store import Store, atomic_write_text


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


class BriefIndexRecoveryAndPerfTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.index: BriefIndex = self.store.index

    def tearDown(self):
        self.tmp.cleanup()

    def test_is_corruption_error_distinguishes_corruption_from_locks_and_io(self):
        for exc in (
            sqlite3.DatabaseError("database disk image is malformed"),
            sqlite3.DatabaseError("file is not a database"),
            sqlite3.OperationalError("database disk image is malformed"),
            sqlite3.DatabaseError("malformed database schema"),
            sqlite3.DatabaseError("index corrupted"),
        ):
            self.assertTrue(idx_mod._is_corruption_error(exc), msg=f"expected True for {exc!r}")

        for exc in (
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database table is locked"),
            sqlite3.OperationalError("database is busy"),
            sqlite3.OperationalError("attempt to write a readonly database"),
            sqlite3.OperationalError("unable to open database file"),
            sqlite3.OperationalError("disk I/O error"),
            sqlite3.OperationalError("no such table: briefs"),
            sqlite3.OperationalError("fts5: syntax error near '*'"),
            RuntimeError("database disk image is malformed"),
        ):
            self.assertFalse(idx_mod._is_corruption_error(exc), msg=f"expected False for {exc!r}")

    def test_locked_operational_error_never_triggers_wipe_or_rebuild(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Copper rallies")]))
        self.index.sync()
        original_bytes = self.index.db_path.read_bytes()

        with (
            mock.patch.object(self.index, "rebuild", side_effect=AssertionError("must not rebuild on lock")) as m_rebuild,
            mock.patch.object(self.index, "_connect", side_effect=sqlite3.OperationalError("database is locked")),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.index.archive_entries()
            m_rebuild.assert_not_called()

        # Database file was never unlinked or wiped.
        self.assertTrue(self.index.db_path.exists())
        self.assertEqual(self.index.db_path.read_bytes(), original_bytes)
        self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Copper rallies", 1)])

    def test_corruption_triggers_safe_atomic_rebuild_without_losing_data(self):
        self.store.save(_brief("2026-11-21", [_story("a1", "Solar grid expands", topics=["Energy"])]))
        self.store.save(_brief("2026-11-22", [_story("b1", "Chip tariffs rise", topics=["Trade"])]))
        self.index.sync()

        # Corrupt the live sqlite file.
        self.index.db_path.write_bytes(b"corrupt non-sqlite garbage bytes" * 8)

        with self.assertLogs("brief.index", level="WARNING") as logs:
            entries = self.index.archive_entries()

        self.assertTrue(any("rebuilding" in m for m in logs.output))
        self.assertEqual(entries, [("2026-11-22", "Chip tariffs rise", 1), ("2026-11-21", "Solar grid expands", 1)])
        self.assertEqual(len(self.index.search("tariffs")), 1)
        # No leftover temporary rebuild files.
        leftovers = [p.name for p in self.index.root.iterdir() if ".rebuild" in p.name]
        self.assertEqual(leftovers, [])

    def test_concurrent_readers_upsert_and_rebuild_without_errors(self):
        for day_num in range(10, 16):
            day = f"2026-11-{day_num:02d}"
            self.store.save(_brief(day, [_story(f"s{day_num}", f"Energy story {day_num}", topics=["Energy", "Markets"])]))
        self.index.sync()

        errors: list[BaseException] = []
        barrier = threading.Barrier(6)

        def reader(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(15):
                    entries = self.index.archive_entries()
                    self.assertGreaterEqual(len(entries), 6)
                    hits = self.index.search("Energy")
                    self.assertGreaterEqual(len(hits), 6)
                    topics = self.index.topics()
                    self.assertTrue(any(t.slug == "energy" for t in topics))
            except BaseException as exc:
                errors.append(exc)

        def upserter() -> None:
            try:
                barrier.wait(timeout=5)
                for i in range(6):
                    day = f"2026-11-{20 + i:02d}"
                    b = _brief(day, [_story(f"u{i}", f"Energy update {i}", topics=["Energy"])])
                    self.store.save(b)
            except BaseException as exc:
                errors.append(exc)

        def rebuilder() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(3):
                    self.index.rebuild()
            except BaseException as exc:
                errors.append(exc)

        threads = [
            *(threading.Thread(target=reader, args=(i,)) for i in range(4)),
            threading.Thread(target=upserter),
            threading.Thread(target=rebuilder),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(self.index.dates()), 12)

    def test_connect_sets_temp_store_memory(self):
        con = self.index._connect()
        try:
            mode = con.execute("PRAGMA temp_store").fetchone()[0]
        finally:
            con.close()
        # SQLite PRAGMA temp_store = MEMORY reports integer 2.
        self.assertEqual(mode, 2)

    def test_query_reuses_single_connection_and_o1_fast_path_skips_dir_scan(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Wind farms expand", topics=["Energy"])]))
        # Warm sync caches briefs_dir mtime.
        self.index.sync()

        connect_calls = 0
        real_connect = self.index._connect

        def spy_connect():
            nonlocal connect_calls
            connect_calls += 1
            return real_connect()

        with (
            mock.patch.object(idx_mod, "_scan_brief_files", side_effect=AssertionError("must not rescan unchanged briefs/")),
            mock.patch.object(self.index, "_connect", side_effect=spy_connect),
        ):
            self.assertEqual(self.index.sync(), 0)
            self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Wind farms expand", 1)])
            self.assertEqual(len(self.index.search("wind")), 1)
            self.assertEqual(len(self.index.topics()), 1)

        # 4 calls above (sync + 3 queries) -> at most 1 connection per call (never 2!).
        self.assertLessEqual(connect_calls, 4)

        # Writing a new brief externally updates briefs_dir mtime -> picked up immediately.
        ext_path = self.store.briefs / "2026-11-23.json"
        b2 = _brief("2026-11-23", [_story("s2", "Cobalt supply tightens", topics=["Metals"])])
        atomic_write_text(ext_path, json.dumps(b2.to_dict()))
        # Guarantee directory mtime advances even on coarse filesystem clocks.
        st = self.store.briefs.stat()
        os.utime(self.store.briefs, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

        hits = self.index.search("cobalt")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].date, "2026-11-23")

    def test_schema_migration_and_skip_ddl_when_user_version_matches(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Initial headline")]))
        self.index.sync()

        # When user_version matches SCHEMA_VERSION, _ensure_schema skips executescript & journal_mode PRAGMA.
        con = self.index._connect()
        try:
            executed: list[str] = []
            real_con = con

            class SpyCon:
                def execute(self, sql: str, *args, **kwargs):
                    executed.append(sql.strip())
                    return real_con.execute(sql, *args, **kwargs)

                def executescript(self, sql: str):
                    raise AssertionError("executescript must be skipped when user_version matches")

                def commit(self):
                    return real_con.commit()

            self.index._ensure_schema(SpyCon())  # type: ignore[arg-type]
            self.assertEqual(executed, ["PRAGMA user_version"])
        finally:
            con.close()

        # Simulate older schema version -> migrates cleanly and re-indexes briefs.
        con = self.index._connect()
        try:
            con.execute("PRAGMA user_version = 999")
            con.commit()
        finally:
            con.close()

        self.index.sync()
        con = self.index._connect()
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], idx_mod.SCHEMA_VERSION)
        finally:
            con.close()
        self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Initial headline", 1)])

    def test_search_syntax_error_warns_and_returns_empty_while_lock_error_propagates(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Inflation cools")]))
        self.index.sync()

        # FTS5 syntax OperationalError logs WARNING and returns [].
        class SyntaxFailCon:
            def execute(self, sql: str, *args, **kwargs):
                if "MATCH" in sql:
                    raise sqlite3.OperationalError("fts5: syntax error near '\"'")
                return mock.MagicMock(fetchone=lambda: (idx_mod.SCHEMA_VERSION,))

            def close(self):
                pass

        with (
            mock.patch.object(self.index, "_connect", return_value=SyntaxFailCon()),
            self.assertLogs("brief.index", level="WARNING"),
        ):
            self.assertEqual(self.index.search("inflation"), [])

        # Non-syntax OperationalError (e.g. disk I/O error) must NOT be swallowed as [].
        class IoFailCon:
            def execute(self, sql: str, *args, **kwargs):
                if "MATCH" in sql:
                    raise sqlite3.OperationalError("disk I/O error")
                return mock.MagicMock(fetchone=lambda: (idx_mod.SCHEMA_VERSION,))

            def close(self):
                pass

        with mock.patch.object(self.index, "_connect", return_value=IoFailCon()):
            with self.assertRaises(sqlite3.OperationalError):
                self.index.search("inflation")

    def test_topics_deterministic_ordering_and_mixed_script_slugs(self):
        self.assertEqual(slugify("Économie & Finance"), "economie-finance")
        self.assertEqual(slugify("東京"), "東京")
        self.assertEqual(slugify("C++ / Rust"), "c-rust")
        self.assertEqual(slugify("---"), "")

        self.store.save(
            _brief(
                "2026-11-22",
                [
                    _story("s1", "Story one", topics=["Zebra", "Alpha", "東京"]),
                    _story("s2", "Story two", topics=["Beta"]),
                ],
            )
        )
        # All 4 topics have count=1 and latest_date=2026-11-22 -> ordered by name ASC.
        topics = self.index.topics()
        self.assertEqual([t.name for t in topics], ["Alpha", "Beta", "Zebra", "東京"])

    def test_pagination_offsets_search_count_and_topic_summary(self):
        stories = [
            _story(f"s{i}", f"Energy report number {i}", summary="Power grid market update.", weight=5 - (i % 3), topics=["Energy"])
            for i in range(6)
        ]
        self.store.save(_brief("2026-11-22", stories))

        self.assertEqual(self.index.search_count("Energy"), 6)
        self.assertEqual(self.index.search_count("---"), 0)

        page1 = self.index.search("Energy", limit=2, offset=0)
        page2 = self.index.search("Energy", limit=2, offset=2)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page2), 2)
        self.assertEqual({h.headline for h in page1} & {h.headline for h in page2}, set())

        summary = self.index.topic_summary("energy")
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual((summary.slug, summary.name, summary.count, summary.first_date, summary.latest_date),
                         ("energy", "Energy", 6, "2026-11-22", "2026-11-22"))
        self.assertIsNone(self.index.topic_summary("missing-topic"))

        tl1 = self.index.topic_timeline("energy", limit=2, offset=0)
        tl2 = self.index.topic_timeline("energy", limit=2, offset=2)
        self.assertEqual(len(tl1), 2)
        self.assertEqual(len(tl2), 2)
        self.assertEqual({e.headline for e in tl1} & {e.headline for e in tl2}, set())

    def test_mismatched_brief_date_normalized_to_filename_stem_and_bad_dates_ignored(self):
        # File named 2026-11-22.json contains internal date "2099-01-01" -> normalized to 2026-11-22.
        b = _brief("2099-01-01", [_story("m1", "Normalised date story", topics=["Policy"])])
        (self.store.briefs / "2026-11-22.json").write_text(json.dumps(b.to_dict()), encoding="utf-8")
        # Impossible calendar date filename is ignored.
        (self.store.briefs / "2026-02-30.json").write_text(json.dumps(b.to_dict()), encoding="utf-8")

        self.index.sync(force=True)
        self.assertEqual(self.index.dates(), ["2026-11-22"])
        self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Normalised date story", 1)])

        # Rebuild also normalizes brief.date to filename stem.
        self.index.rebuild()
        self.assertEqual(self.index.dates(), ["2026-11-22"])
        self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Normalised date story", 1)])

    def test_rebuild_keeps_delete_mode_when_stale_wal_unlink_fails(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Energy update")]))
        self.index.sync()

        wal_path = Path(f"{self.index.db_path}-wal")
        wal_path.write_bytes(b"stale wal bytes")
        real_unlink = Path.unlink

        def fail_wal_unlink(self_p: Path, *args, **kwargs):
            if self_p == wal_path:
                raise PermissionError("busy wal")
            return real_unlink(self_p, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_wal_unlink),
            self.assertLogs("brief.index", level="WARNING") as logs,
        ):
            self.index.rebuild()

        self.assertTrue(any("wal" in m.lower() or "delete" in m.lower() for m in logs.output))
        # Header format version bytes 18..19 stay (1, 1) (DELETE mode), proving WAL switch was skipped.
        self.assertEqual(self.index.db_path.read_bytes()[18:20], b"\x01\x01")
        wal_path.unlink(missing_ok=True)
        con = self.index._connect()
        try:
            jmode = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        finally:
            con.close()
        self.assertEqual(jmode, "delete")

    def test_cross_process_swap_flock_uses_lock_sh_for_reads_and_lock_ex_for_rebuild(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Trade talks")]))
        self.index.sync()

        ops: list[int] = []

        class FakeFcntl:
            LOCK_SH = 1
            LOCK_EX = 2
            LOCK_UN = 8

            @staticmethod
            def flock(_fd: int, op: int) -> None:
                ops.append(op)

        with mock.patch.object(idx_mod, "fcntl", FakeFcntl):
            self.assertEqual(self.index.archive_entries(), [("2026-11-22", "Trade talks", 1)])
            self.assertIn(FakeFcntl.LOCK_SH, ops)
            ops.clear()
            self.index.rebuild()
            self.assertIn(FakeFcntl.LOCK_EX, ops)

    def test_is_db_healthy_detects_corrupt_fts5_shadow_table(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Hydrogen fuel")]))
        self.index.sync()
        self.assertTrue(self.index._is_db_healthy())

        # Drop items_fts shadow table while keeping briefs table and user_version intact.
        con = self.index._connect()
        try:
            con.execute("DROP TABLE items_fts")
            con.commit()
        finally:
            con.close()

        self.assertFalse(self.index._is_db_healthy())

    def test_double_checked_sync_prevents_thundering_herd_scans_and_rwgate_interrupt(self):
        self.store.save(_brief("2026-11-22", [_story("s1", "Grid power")]))
        self.index.sync()

        # Simulate stale _sync_state entering lock, where another thread already updated _sync_state before we acquire it.
        fresh_state = self.index._sync_state
        self.index._sync_state = None
        scan_calls = 0
        real_scan = idx_mod._scan_brief_files

        def spy_scan(d: Path):
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(d)

        from contextlib import contextmanager

        @contextmanager
        def lock_that_simulates_peer_sync(_path: Path):
            self.index._sync_state = fresh_state
            yield

        with (
            mock.patch.object(idx_mod, "file_lock", lock_that_simulates_peer_sync),
            mock.patch.object(idx_mod, "_scan_brief_files", side_effect=spy_scan),
        ):
            self.assertEqual(self.index.sync(force=False), 0)
            self.assertEqual(scan_calls, 0)

        # If _RWGate.write() is interrupted during wait(), blocked readers must wake up cleanly.
        gate = idx_mod._RWGate()
        reader_done = threading.Event()
        with gate.read():
            # Patch wait() on gate._cond to raise InterruptedError on the writer's wait.
            with mock.patch.object(gate._cond, "wait", side_effect=InterruptedError("cancelled")):
                with self.assertRaises(InterruptedError):
                    with gate.write():
                        pass

        def try_read() -> None:
            with gate.read():
                reader_done.set()

        t = threading.Thread(target=try_read)
        t.start()
        self.assertTrue(reader_done.wait(timeout=2.0))
        t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
