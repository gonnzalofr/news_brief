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
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .model import Brief
from .store import _DATE, file_lock, load_brief_file

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_QUERY_PARTS_RE = re.compile(r'"([^"]+)"|([^"]+)')
_MAX_QUERY_TERMS = 16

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
    """Map date -> (path, mtime_ns, file_size) for every YYYY-MM-DD.json in briefs_dir."""
    found: dict[str, tuple[Path, int, int]] = {}
    try:
        with os.scandir(briefs_dir) as it:
            for entry in it:
                name = entry.name
                if name.endswith(".json") and len(name) == 15:
                    stem = name[:-5]
                    if _DATE.match(stem):
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        found[stem] = (Path(entry.path), st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return {}
    return found


class BriefIndex:
    """Rebuildable SQLite FTS5 sidecar index for DATA_DIR/briefs/*.json."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.briefs_dir = self.root / "briefs"
        self.db_path = self.root / "index.sqlite3"
        self._lock_path = self.root / ".index.lock"

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA busy_timeout = 5000")
        except BaseException:
            con.close()
            raise
        return con

    def _remove_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)

    def _ensure_schema(self, con: sqlite3.Connection) -> None:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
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
        else:
            con.executescript(_SCHEMA_SQL)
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

    def _with_recovery(self, fn):
        """Run a DB operation; if index.sqlite3 is corrupt, wipe and rebuild once."""
        try:
            return fn()
        except sqlite3.DatabaseError as exc:
            log.warning("Search index %s is corrupt (%s); rebuilding from briefs", self.db_path, exc)
            self.rebuild()
            return fn()

    def rebuild(self) -> int:
        """Drop and rebuild index.sqlite3 from DATA_DIR/briefs/*.json."""
        with file_lock(self._lock_path):
            self._remove_db_files()
        return self.sync()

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
            with file_lock(self._lock_path):
                con = self._connect()
                try:
                    self._ensure_schema(con)
                    self._write_brief(con, brief, mtime_ns, file_size)
                    con.commit()
                finally:
                    con.close()

        self._with_recovery(_op)

    def sync(self) -> int:
        """Incrementally sync index.sqlite3 against DATA_DIR/briefs/*.json. Returns count of changes."""

        def _op() -> int:
            on_disk = _scan_brief_files(self.briefs_dir)
            # Fast read-only check before taking the write lock when DB already exists.
            if self.db_path.exists():
                con = self._connect()
                try:
                    version = con.execute("PRAGMA user_version").fetchone()[0]
                    if version == SCHEMA_VERSION:
                        indexed = {
                            r["date"]: (r["mtime_ns"], r["file_size"])
                            for r in con.execute("SELECT date, mtime_ns, file_size FROM briefs")
                        }
                        skipped = {
                            r["date"]: (r["mtime_ns"], r["file_size"])
                            for r in con.execute("SELECT date, mtime_ns, file_size FROM skipped_files")
                        }
                        if (
                            set(on_disk) == (set(indexed) | set(skipped))
                            and all(
                                (indexed.get(d) or skipped.get(d)) == (mtime, size)
                                for d, (_, mtime, size) in on_disk.items()
                            )
                        ):
                            return 0
                finally:
                    con.close()

            with file_lock(self._lock_path):
                on_disk = _scan_brief_files(self.briefs_dir)
                con = self._connect()
                try:
                    self._ensure_schema(con)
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
                        if brief.date != day:
                            brief = Brief(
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
                        self._write_brief(con, brief, mtime_ns, file_size)
                        changes += 1

                    if changes:
                        con.commit()
                    return changes
                finally:
                    con.close()

        return self._with_recovery(_op)

    def _query(self, fn):
        def _op():
            con = self._connect()
            try:
                return fn(con)
            finally:
                con.close()

        self.sync()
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

    def search(self, query: str, limit: int = 50) -> list[SearchHit]:
        """Full-text search across stories, summaries, lines, reads and outlets."""
        fts_query = escape_fts_query(query)
        if not fts_query:
            return []
        capped = max(1, min(int(limit), 200))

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
                    LIMIT ?
                    """,
                    (fts_query, capped),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                log.debug("FTS5 search rejected query %r (%r): %s", query, fts_query, exc)
                return []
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
                        "best_key": (r["n"], r["latest"]),
                    }
                else:
                    entry["count"] = int(entry["count"]) + r["n"]
                    if r["latest"] > str(entry["latest"]):
                        entry["latest"] = r["latest"]
                    if r["first"] < str(entry["first"]):
                        entry["first"] = r["first"]
                    cand_key = (r["n"], r["latest"])
                    if cand_key > entry["best_key"]:  # type: ignore[operator]
                        entry["best_name"] = r["name"]
                        entry["best_key"] = cand_key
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
            # Sort by story count descending, then latest date descending, then slug ascending.
            out.sort(key=lambda t: (-t.count, tuple(-ord(c) for c in t.latest_date), t.slug))
            return out

        return self._query(_fetch)

    def topic_timeline(self, slug: str, limit: int = 200) -> list[TopicEntry]:
        """All stories for a normalised topic slug, newest first."""
        norm = slugify(slug)
        if not norm:
            return []
        capped = max(1, min(int(limit), 500))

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
                LIMIT ?
                """,
                (norm, capped),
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
