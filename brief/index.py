"""Rebuildable sidecar SQLite FTS5 index at DATA_DIR/index.sqlite3.

Incrementally synced against DATA_DIR/briefs/*.json (by date, mtime and file size) on startup
and on Store.save(). Powers O(1) archive listings, full-text search, topic directory and
topic timelines without reading brief JSON files on every request.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # Windows: fall back to in-process _RWGate
    fcntl = None  # type: ignore[assignment]

from .model import Brief
from .store import file_lock, load_brief_file, valid_date

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_QUERY_PARTS_RE = re.compile(r'"([^"]+)"|([^"]+)')
_MAX_QUERY_TERMS = 16
_SYNC_FALLBACK_INTERVAL = 30.0  # seconds between periodic directory rescans when mtime is unchanged

_CORRUPTION_CODES = frozenset({11, 26})  # SQLITE_CORRUPT (11), SQLITE_NOTADB (26)
_NON_CORRUPTION_MARKERS = (
    "locked",
    "busy",
    "readonly",
    "read-only",
    "unable to open",
    "disk i/o",
    "i/o error",
    "no such table",
    "no such column",
    "syntax",
    "fts5",
    "cantopen",
    "permission",
)
_CORRUPTION_MARKERS = (
    "database disk image is malformed",
    "file is not a database",
    "malformed",
    "corrupt",
    "not a database",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS briefs (
    date TEXT PRIMARY KEY,
    issued TEXT NOT NULL,
    lead_headline TEXT NOT NULL,
    story_count INTEGER NOT NULL,
    candidates INTEGER NOT NULL,
    writer TEXT NOT NULL,
    by_model INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    file_size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS skipped_files (
    date TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    file_size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brief_date TEXT NOT NULL REFERENCES briefs(date) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    pos INTEGER NOT NULL,
    headline TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT NOT NULL,
    source TEXT NOT NULL,
    label TEXT NOT NULL,
    access TEXT NOT NULL,
    place TEXT NOT NULL,
    weight INTEGER NOT NULL,
    published TEXT NOT NULL,
    topics_json TEXT NOT NULL,
    topics_text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_date ON items(brief_date);

CREATE TABLE IF NOT EXISTS story_topics (
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    brief_date TEXT NOT NULL REFERENCES briefs(date) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    weight INTEGER NOT NULL,
    PRIMARY KEY (slug, item_id)
);
CREATE INDEX IF NOT EXISTS idx_story_topics_slug_date ON story_topics(slug, brief_date DESC);
CREATE INDEX IF NOT EXISTS idx_story_topics_date ON story_topics(brief_date);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    headline,
    body,
    topics_text,
    place,
    source,
    label,
    content='items',
    content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, headline, body, topics_text, place, source, label)
    VALUES (new.id, new.headline, new.body, new.topics_text, new.place, new.source, new.label);
END;

CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, headline, body, topics_text, place, source, label)
    VALUES ('delete', old.id, old.headline, old.body, old.topics_text, old.place, old.source, old.label);
END;
"""


class _RWGate:
    """Writer-preferring in-process read/write gate for safe atomic DB file swaps."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def read(self) -> Iterator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
                if not self._writer:
                    self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


_GATES_GUARD = threading.Lock()
_DB_GATES: dict[Path, _RWGate] = {}


def _rw_gate_for(path: Path) -> _RWGate:
    key = path.resolve()
    with _GATES_GUARD:
        gate = _DB_GATES.get(key)
        if gate is None:
            gate = _RWGate()
            _DB_GATES[key] = gate
        return gate


def _is_corruption_error(exc: Exception) -> bool:
    """Return True only for genuine SQLite database corruption, never for lock/busy/I/O/readonly errors."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in _CORRUPTION_CODES:
        return True
    msg = str(exc).lower()
    if any(marker in msg for marker in _NON_CORRUPTION_MARKERS):
        return False
    return any(marker in msg for marker in _CORRUPTION_MARKERS)


def _is_fts_syntax_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return ("fts5" in msg or "syntax" in msg) and not _is_corruption_error(exc)


@dataclass(frozen=True)
class BriefMeta:
    date: str
    issued: str
    lead_headline: str
    story_count: int
    candidates: int
    writer: str
    by_model: bool


@dataclass(frozen=True)
class SearchHit:
    date: str
    kind: str
    pos: int
    headline: str
    body: str
    url: str
    source: str
    label: str
    access: str
    place: str
    weight: int
    published: str
    topics: tuple[str, ...]
    snippet: str
    rank: float


@dataclass(frozen=True)
class TopicSummary:
    slug: str
    name: str
    count: int
    latest_date: str
    first_date: str


@dataclass(frozen=True)
class TopicEntry:
    date: str
    pos: int
    headline: str
    summary: str
    url: str
    source: str
    label: str
    access: str
    place: str
    weight: int
    published: str
    topics: tuple[str, ...]
    topic_name: str


def slugify(topic: str) -> str:
    """Normalise a topic label to a lowercase URL slug ('US markets' -> 'us-markets')."""
    folded = unicodedata.normalize("NFKD", topic).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    if slug:
        return slug
    return re.sub(r"[\W_]+", "-", topic.strip().lower(), flags=re.UNICODE).strip("-")


def escape_fts_query(query: str) -> str:
    """Turn arbitrary user text into a safe FTS5 MATCH query that never raises OperationalError."""
    if not query or not query.strip():
        return ""
    terms: list[str] = []
    for match in _QUERY_PARTS_RE.finditer(query):
        quoted, plain = match.group(1), match.group(2)
        if quoted is not None:
            tokens = _TOKEN_RE.findall(quoted)
            if tokens:
                phrase = " ".join(tokens[:_MAX_QUERY_TERMS])
                terms.append(f'"{phrase}"')
        elif plain is not None:
            for tok in _TOKEN_RE.findall(plain):
                terms.append(f'"{tok}"')
        if len(terms) >= _MAX_QUERY_TERMS:
            break
    return " ".join(terms[:_MAX_QUERY_TERMS])


def _parse_topics(raw: str) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        vals = json.loads(raw)
        return tuple(str(x) for x in vals if isinstance(x, str))
    except (json.JSONDecodeError, TypeError):
        return ()


def _scan_brief_files(briefs_dir: Path) -> dict[str, tuple[Path, int, int]]:
    """Map date -> (path, mtime_ns, file_size) for every valid YYYY-MM-DD.json in briefs_dir."""
    found: dict[str, tuple[Path, int, int]] = {}
    try:
        with os.scandir(briefs_dir) as it:
            for entry in it:
                name = entry.name
                if name.endswith(".json") and len(name) == 15:
                    stem = name[:-5]
                    if valid_date(stem):
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        found[stem] = (Path(entry.path), st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return {}
    return found


def _normalise_brief_date(brief: Brief, day: str) -> Brief:
    if brief.date == day:
        return brief
    return Brief(
        date=day,
        issued=brief.issued,
        window_start=brief.window_start,
        window_end=brief.window_end,
        candidates=brief.candidates,
        stories=brief.stories,
        lines=brief.lines,
        reads=brief.reads,
        writer=brief.writer,
        failures=brief.failures,
    )


def _file_was_replaced(
    before: tuple[int, int, int] | None,
    current: tuple[int, int, int] | None,
) -> bool:
    if before is None or current is None:
        return False
    if before[0] != 0 and current[0] != 0:
        return current[0] != before[0]
    return current != before


class BriefIndex:
    """Rebuildable SQLite FTS5 sidecar index for DATA_DIR/briefs/*.json."""

    def __init__(self, root: Path, *, sync_interval: float = _SYNC_FALLBACK_INTERVAL):
        self.root = Path(root)
        self.briefs_dir = self.root / "briefs"
        self.db_path = self.root / "index.sqlite3"
        self._lock_path = self.root / ".index.lock"
        self._swap_lock_path = self.root / ".index.swap.lock"
        self._rw_gate = _rw_gate_for(self.db_path)
        self._sync_interval = max(0.0, float(sync_interval))
        self._sync_state: tuple[int | None, float, bool] | None = None

    @contextmanager
    def _read_swap_lock(self) -> Iterator[None]:
        """Shared in-process + cross-process lock preventing swap-under-reader races on POSIX."""
        with self._rw_gate.read():
            if fcntl is None:
                yield
                return
            self._swap_lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._swap_lock_path, "a+b") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _write_swap_lock(self) -> Iterator[None]:
        """Exclusive in-process + cross-process lock held only around os.replace + WAL switch."""
        with self._rw_gate.write():
            if fcntl is None:
                yield
                return
            self._swap_lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._swap_lock_path, "a+b") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _connect(self, path: Path | None = None) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path or self.db_path, timeout=5.0)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA busy_timeout = 5000")
            con.execute("PRAGMA temp_store = MEMORY")
        except BaseException:
            con.close()
            raise
        return con

    def _briefs_dir_mtime_ns(self) -> int | None:
        try:
            return self.briefs_dir.stat().st_mtime_ns
        except OSError:
            return None

    def _db_stat(self) -> tuple[int, int, int] | None:
        try:
            st = self.db_path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _needs_scan(self, *, force: bool) -> bool:
        if force:
            return True
        if not self.db_path.exists():
            return True
        state = self._sync_state
        if state is None:
            return True
        cached_mtime, cached_mono, is_empty = state
        if is_empty:
            return True
        if self._briefs_dir_mtime_ns() != cached_mtime:
            return True
        if (time.monotonic() - cached_mono) >= self._sync_interval:
            return True
        return False

    def _ensure_schema(self, con: sqlite3.Connection, *, wal: bool = True) -> None:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        con.executescript(
            """
            DROP TRIGGER IF EXISTS items_ai;
            DROP TRIGGER IF EXISTS items_ad;
            DROP TABLE IF EXISTS items_fts;
            DROP TABLE IF EXISTS story_topics;
            DROP TABLE IF EXISTS items;
            DROP TABLE IF EXISTS skipped_files;
            DROP TABLE IF EXISTS briefs;
            """
        )
        con.executescript(_SCHEMA_SQL)
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.commit()
        if wal:
            con.execute("PRAGMA journal_mode = WAL")

    def _delete_day(self, con: sqlite3.Connection, day: str) -> None:
        con.execute("DELETE FROM story_topics WHERE brief_date = ?", (day,))
        con.execute("DELETE FROM items WHERE brief_date = ?", (day,))
        con.execute("DELETE FROM briefs WHERE date = ?", (day,))

    def _write_brief(self, con: sqlite3.Connection, brief: Brief, mtime_ns: int, file_size: int) -> None:
        self._delete_day(con, brief.date)
        con.execute("DELETE FROM skipped_files WHERE date = ?", (brief.date,))
        lead_headline = brief.stories[0].headline if brief.stories else "Nothing new"
        con.execute(
            """
            INSERT INTO briefs(date, issued, lead_headline, story_count, candidates, writer, by_model, mtime_ns, file_size)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                brief.date,
                brief.issued,
                lead_headline,
                len(brief.stories),
                brief.candidates,
                brief.writer,
                1 if brief.writer else 0,
                mtime_ns,
                file_size,
            ),
        )
        for pos, s in enumerate(brief.stories, 1):
            topics_json = json.dumps(s.topics, ensure_ascii=False)
            topics_text = " ".join(s.topics)
            cur = con.execute(
                """
                INSERT INTO items(brief_date, kind, pos, headline, body, url, source, label, access, place, weight, published, topics_json, topics_text)
                VALUES (?, 'story', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    brief.date,
                    pos,
                    s.headline,
                    s.summary,
                    s.url,
                    s.source,
                    s.label,
                    s.access,
                    s.place,
                    s.weight,
                    s.published,
                    topics_json,
                    topics_text,
                ),
            )
            item_id = cur.lastrowid
            seen_slugs: set[str] = set()
            for topic in s.topics:
                slug = slugify(topic)
                if not slug or slug in seen_slugs:
                    continue
                seen_slugs.add(slug)
                con.execute(
                    """
                    INSERT OR REPLACE INTO story_topics(slug, name, brief_date, item_id, weight)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (slug, topic.strip(), brief.date, item_id, s.weight),
                )

        for pos, x in enumerate(brief.lines, 1):
            con.execute(
                """
                INSERT INTO items(brief_date, kind, pos, headline, body, url, source, label, access, place, weight, published, topics_json, topics_text)
                VALUES (?, 'line', ?, ?, '', ?, ?, ?, ?, '', 0, ?, '[]', '')
                """,
                (brief.date, pos, x.text, x.url, x.source, x.label, x.access, x.published),
            )

        for pos, r in enumerate(brief.reads, 1):
            con.execute(
                """
                INSERT INTO items(brief_date, kind, pos, headline, body, url, source, label, access, place, weight, published, topics_json, topics_text)
                VALUES (?, 'read', ?, ?, ?, ?, ?, ?, ?, '', 0, ?, '[]', '')
                """,
                (brief.date, pos, r.headline, r.note, r.url, r.source, r.label, r.access, r.published),
            )

    def _populate_con(self, con: sqlite3.Connection, on_disk: dict[str, tuple[Path, int, int]]) -> int:
        indexed = {
            r["date"]: (r["mtime_ns"], r["file_size"])
            for r in con.execute("SELECT date, mtime_ns, file_size FROM briefs")
        }
        skipped = {
            r["date"]: (r["mtime_ns"], r["file_size"])
            for r in con.execute("SELECT date, mtime_ns, file_size FROM skipped_files")
        }
        changes = 0
        for stale in (set(indexed) | set(skipped)) - set(on_disk):
            self._delete_day(con, stale)
            con.execute("DELETE FROM skipped_files WHERE date = ?", (stale,))
            changes += 1

        for day, (path, mtime_ns, file_size) in sorted(on_disk.items()):
            if indexed.get(day) == (mtime_ns, file_size):
                continue
            if skipped.get(day) == (mtime_ns, file_size):
                continue
            brief = load_brief_file(path)
            if brief is None:
                self._delete_day(con, day)
                con.execute(
                    "INSERT OR REPLACE INTO skipped_files(date, mtime_ns, file_size) VALUES (?, ?, ?)",
                    (day, mtime_ns, file_size),
                )
                changes += 1
                continue
            self._write_brief(con, _normalise_brief_date(brief, day), mtime_ns, file_size)
            changes += 1

        if changes:
            con.commit()
        return changes

    def _sync_locked(self, con: sqlite3.Connection) -> int:
        self._ensure_schema(con, wal=True)
        dir_mtime_ns = self._briefs_dir_mtime_ns()
        on_disk = _scan_brief_files(self.briefs_dir)
        changes = self._populate_con(con, on_disk)
        self._sync_state = (dir_mtime_ns, time.monotonic(), len(on_disk) == 0)
        return changes

    def _rebuild_locked(self) -> int:
        """Build a fresh DB in a sibling temp file (DELETE mode) and atomically swap it into place."""
        self.root.mkdir(parents=True, exist_ok=True)
        dir_mtime_ns = self._briefs_dir_mtime_ns()
        on_disk = _scan_brief_files(self.briefs_dir)
        tmp_db = self.root / f".index.sqlite3.{os.getpid()}.{threading.get_ident()}.rebuild"

        def _cleanup_tmp() -> None:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(f"{tmp_db}{suffix}").unlink(missing_ok=True)
                except OSError:
                    pass

        _cleanup_tmp()
        try:
            con = self._connect(tmp_db)
            try:
                con.execute("PRAGMA journal_mode = DELETE")
                self._ensure_schema(con, wal=False)
                changes = self._populate_con(con, on_disk)
                con.commit()
            finally:
                con.close()

            with self._write_swap_lock():
                os.replace(tmp_db, self.db_path)
                stale_wal_or_shm = False
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(f"{self.db_path}{suffix}")
                    try:
                        sidecar.unlink(missing_ok=True)
                    except OSError as exc:
                        if suffix in ("-wal", "-shm"):
                            stale_wal_or_shm = True
                            log.warning(
                                "Could not remove stale %s (%s); keeping rebuilt index in DELETE journal mode",
                                sidecar,
                                exc,
                            )
                if not stale_wal_or_shm:
                    con2 = self._connect(self.db_path)
                    try:
                        con2.execute("PRAGMA journal_mode = WAL")
                    finally:
                        con2.close()
                self._sync_state = (dir_mtime_ns, time.monotonic(), len(on_disk) == 0)
            return changes
        except BaseException:
            _cleanup_tmp()
            raise

    def _is_db_healthy(self) -> bool:
        try:
            with self._read_swap_lock():
                con = self._connect()
                try:
                    if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                        return False
                    qc = con.execute("PRAGMA quick_check(1)").fetchone()
                    if qc is None or str(qc[0]).lower() != "ok":
                        return False
                    con.execute("SELECT 1 FROM briefs LIMIT 1").fetchone()
                    con.execute("SELECT rowid FROM items_fts LIMIT 1").fetchone()
                    return True
                finally:
                    con.close()
        except sqlite3.DatabaseError:
            return False

    def _recover_from_corruption(self, before_stat: tuple[int, int, int] | None) -> None:
        with file_lock(self._lock_path):
            # If another thread/process already swapped in a healthy DB, skip redundant rebuild.
            if _file_was_replaced(before_stat, self._db_stat()) and self._is_db_healthy():
                self._sync_state = None
                return
            self._rebuild_locked()

    def _with_recovery(self, fn):
        """Run a DB operation; if index.sqlite3 is genuinely corrupt, atomically rebuild once."""
        before_stat = self._db_stat()
        try:
            return fn()
        except sqlite3.DatabaseError as exc:
            if not _is_corruption_error(exc):
                raise
            log.warning("Search index %s is corrupt (%s); rebuilding from briefs", self.db_path, exc)
            self._recover_from_corruption(before_stat)
            return fn()

    def rebuild(self) -> int:
        """Atomically rebuild index.sqlite3 from DATA_DIR/briefs/*.json under .index.lock."""
        with file_lock(self._lock_path):
            return self._rebuild_locked()

    def upsert_brief(self, brief: Brief, path: Path | None = None) -> None:
        """Incrementally index a single saved Brief without rescanning the archive."""
        mtime_ns = 0
        file_size = 0
        target = path or (self.briefs_dir / f"{brief.date}.json")
        try:
            st = target.stat()
            mtime_ns, file_size = st.st_mtime_ns, st.st_size
        except OSError:
            pass

        def _op() -> None:
            with file_lock(self._lock_path), self._read_swap_lock():
                con = self._connect()
                try:
                    self._ensure_schema(con, wal=True)
                    self._write_brief(con, brief, mtime_ns, file_size)
                    con.commit()
                finally:
                    con.close()

        self._with_recovery(_op)

    def sync(self, force: bool = False) -> int:
        """Incrementally sync index.sqlite3 against DATA_DIR/briefs/*.json. Returns count of changes."""

        def _op() -> int:
            if not self._needs_scan(force=force):
                with self._read_swap_lock():
                    con = self._connect()
                    try:
                        if con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                            return 0
                    finally:
                        con.close()

            with file_lock(self._lock_path), self._read_swap_lock():
                con = self._connect()
                try:
                    if not (
                        force
                        or self._needs_scan(force=False)
                        or con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                    ):
                        return 0
                    return self._sync_locked(con)
                finally:
                    con.close()

        return self._with_recovery(_op)

    def _query(self, fn):
        def _op():
            if not self._needs_scan(force=False):
                with self._read_swap_lock():
                    con = self._connect()
                    try:
                        if con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                            return fn(con)
                    finally:
                        con.close()

            with file_lock(self._lock_path), self._read_swap_lock():
                con = self._connect()
                try:
                    if (
                        self._needs_scan(force=False)
                        or con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
                    ):
                        self._sync_locked(con)
                    return fn(con)
                finally:
                    con.close()

        return self._with_recovery(_op)

    def dates(self) -> list[str]:
        """All valid indexed brief dates, oldest first."""
        return self._query(lambda con: [r["date"] for r in con.execute("SELECT date FROM briefs ORDER BY date ASC")])

    def archive_entries(self) -> list[tuple[str, str, int]]:
        """O(1) archive summary: (date, lead headline, story count), newest first."""
        return self._query(
            lambda con: [
                (r["date"], r["lead_headline"], r["story_count"])
                for r in con.execute("SELECT date, lead_headline, story_count FROM briefs ORDER BY date DESC")
            ]
        )

    def latest_meta(self) -> BriefMeta | None:
        """Metadata for the newest indexed brief without loading its JSON."""

        def _fetch(con: sqlite3.Connection) -> BriefMeta | None:
            row = con.execute(
                "SELECT date, issued, lead_headline, story_count, candidates, writer, by_model "
                "FROM briefs ORDER BY date DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return BriefMeta(
                date=row["date"],
                issued=row["issued"],
                lead_headline=row["lead_headline"],
                story_count=row["story_count"],
                candidates=row["candidates"],
                writer=row["writer"],
                by_model=bool(row["by_model"]),
            )

        return self._query(_fetch)

    def search_count(self, query: str) -> int:
        """Total number of FTS5 hits matching `query` (uncapped by pagination limits)."""
        fts_query = escape_fts_query(query)
        if not fts_query:
            return 0

        def _fetch(con: sqlite3.Connection) -> int:
            try:
                row = con.execute(
                    "SELECT COUNT(*) AS n FROM items_fts WHERE items_fts MATCH ?",
                    (fts_query,),
                ).fetchone()
                return int(row[0]) if row is not None else 0
            except sqlite3.OperationalError as exc:
                if _is_fts_syntax_error(exc):
                    log.warning("FTS5 search_count rejected query %r (%r): %s", query, fts_query, exc)
                    return 0
                raise

        return self._query(_fetch)

    def search(self, query: str, limit: int = 50, offset: int = 0) -> list[SearchHit]:
        """Full-text search across stories, summaries, lines, reads and outlets."""
        fts_query = escape_fts_query(query)
        if not fts_query:
            return []
        capped = max(1, min(int(limit), 200))
        skip = max(0, int(offset))

        def _fetch(con: sqlite3.Connection) -> list[SearchHit]:
            try:
                rows = con.execute(
                    """
                    SELECT
                        i.brief_date, i.kind, i.pos, i.headline, i.body, i.url,
                        i.source, i.label, i.access, i.place, i.weight, i.published, i.topics_json,
                        snippet(items_fts, 1, '', '', '…', 24) AS snip,
                        bm25(items_fts, 5.0, 2.0, 3.0, 1.5, 1.0, 1.0) AS score
                    FROM items_fts
                    JOIN items AS i ON i.id = items_fts.rowid
                    WHERE items_fts MATCH ?
                    ORDER BY score ASC, i.brief_date DESC, i.pos ASC
                    LIMIT ? OFFSET ?
                    """,
                    (fts_query, capped, skip),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if _is_fts_syntax_error(exc):
                    log.warning("FTS5 search rejected query %r (%r): %s", query, fts_query, exc)
                    return []
                raise
            return [
                SearchHit(
                    date=r["brief_date"],
                    kind=r["kind"],
                    pos=r["pos"],
                    headline=r["headline"],
                    body=r["body"],
                    url=r["url"],
                    source=r["source"],
                    label=r["label"],
                    access=r["access"],
                    place=r["place"],
                    weight=r["weight"],
                    published=r["published"],
                    topics=_parse_topics(r["topics_json"]),
                    snippet=r["snip"] or r["body"],
                    rank=float(r["score"]),
                )
                for r in rows
            ]

        return self._query(_fetch)

    def topics(self) -> list[TopicSummary]:
        """All normalised topics with story counts and latest/first brief dates."""

        def _fetch(con: sqlite3.Connection) -> list[TopicSummary]:
            rows = con.execute(
                """
                SELECT slug, name, COUNT(*) AS n, MAX(brief_date) AS latest, MIN(brief_date) AS first
                FROM story_topics
                GROUP BY slug, name
                ORDER BY slug ASC, n DESC, latest DESC, name ASC
                """
            ).fetchall()
            grouped: dict[str, dict[str, object]] = {}
            for r in rows:
                slug = r["slug"]
                entry = grouped.get(slug)
                if entry is None:
                    grouped[slug] = {
                        "count": r["n"],
                        "latest": r["latest"],
                        "first": r["first"],
                        "best_name": r["name"],
                    }
                else:
                    entry["count"] = int(entry["count"]) + r["n"]
                    if r["latest"] > str(entry["latest"]):
                        entry["latest"] = r["latest"]
                    if r["first"] < str(entry["first"]):
                        entry["first"] = r["first"]
            out = [
                TopicSummary(
                    slug=slug,
                    name=str(info["best_name"]),
                    count=int(info["count"]),
                    latest_date=str(info["latest"]),
                    first_date=str(info["first"]),
                )
                for slug, info in grouped.items()
            ]
            # Deterministic ordering: count DESC, latest_date DESC, name ASC, slug ASC.
            out.sort(key=lambda t: (-t.count, tuple(-ord(c) for c in t.latest_date), t.name, t.slug))
            return out

        return self._query(_fetch)

    def topic_summary(self, slug: str) -> TopicSummary | None:
        """Lightweight total count and date span for a single normalised topic slug."""
        norm = slugify(slug)
        if not norm:
            return None

        def _fetch(con: sqlite3.Connection) -> TopicSummary | None:
            rows = con.execute(
                """
                SELECT name, COUNT(*) AS n, MAX(brief_date) AS latest, MIN(brief_date) AS first
                FROM story_topics
                WHERE slug = ?
                GROUP BY name
                ORDER BY n DESC, latest DESC, name ASC
                """,
                (norm,),
            ).fetchall()
            if not rows:
                return None
            total = sum(int(r["n"]) for r in rows)
            latest = max(str(r["latest"]) for r in rows)
            first = min(str(r["first"]) for r in rows)
            return TopicSummary(
                slug=norm,
                name=str(rows[0]["name"]),
                count=total,
                latest_date=latest,
                first_date=first,
            )

        return self._query(_fetch)

    def topic_timeline(self, slug: str, limit: int = 200, offset: int = 0) -> list[TopicEntry]:
        """All stories for a normalised topic slug, newest first."""
        norm = slugify(slug)
        if not norm:
            return []
        capped = max(1, min(int(limit), 500))
        skip = max(0, int(offset))

        def _fetch(con: sqlite3.Connection) -> list[TopicEntry]:
            rows = con.execute(
                """
                SELECT
                    st.brief_date, st.name AS topic_name,
                    i.pos, i.headline, i.body, i.url,
                    i.source, i.label, i.access, i.place, i.weight, i.published, i.topics_json
                FROM story_topics AS st
                JOIN items AS i ON i.id = st.item_id
                WHERE st.slug = ?
                ORDER BY st.brief_date DESC, i.weight DESC, i.pos ASC
                LIMIT ? OFFSET ?
                """,
                (norm, capped, skip),
            ).fetchall()
            return [
                TopicEntry(
                    date=r["brief_date"],
                    pos=r["pos"],
                    headline=r["headline"],
                    summary=r["body"],
                    url=r["url"],
                    source=r["source"],
                    label=r["label"],
                    access=r["access"],
                    place=r["place"],
                    weight=r["weight"],
                    published=r["published"],
                    topics=_parse_topics(r["topics_json"]),
                    topic_name=r["topic_name"],
                )
                for r in rows
            ]

        return self._query(_fetch)
