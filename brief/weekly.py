"""Sunday Weekly Review ("The Week in Brief"): ISO-week compilation, optional narrative synthesis
(DATA_DIR/weekly/<YYYY-Www>.json via fetch-weekly / ingest-weekly), JSON API, and broadsheet HTML."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import uuid
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from . import external, feeds, render
from .config import Config
from .index import slugify
from .model import Also, Brief, iso, label
from .store import Store, atomic_write_text, file_lock

log = logging.getLogger(__name__)

WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})\Z", re.ASCII)
WEEKLY_PENDING_VERSION = 1
WEEKLY_NARRATIVE_VERSION = 1
DEFAULT_WRITER = "an external agent"

MAX_TOPICS = 12
MAX_PLACES = 10
MAX_PARAGRAPHS = 8
MAX_THEMES = 5
MAX_WATCHING = 5
MAX_PROBLEMS = 40
MAX_HEADLINE_CHARS = 300
MAX_STANDFIRST_CHARS = 600
MAX_PARAGRAPH_CHARS = 3000
MAX_THEME_HEADING_CHARS = 200
MAX_THEME_SUMMARY_CHARS = 1500
MAX_THEME_STORY_IDS = 30
MAX_WATCHING_CHARS = 500
MAX_INGEST_BYTES = 256 * 1024

COMMANDS = frozenset({"fetch-weekly", "ingest-weekly"})

WEEKLY_SYSTEM = """\
You are the Sunday editor of a personal weekly news review ("The Week in Brief") for one reader. \
You receive the week's auto-compiled stories, active topics, active places and reading list from \
Monday to Sunday's daily briefs. You do not get the underlying articles themselves.

Write a calm, lucid three-minute editorial lead synthesis that ties the week's events together:
- `headline`: a short, plain broadsheet headline summing up the week (no hype, no clickbait).
- `standfirst`: one plain sentence framing the central thread of the week.
- `paragraphs`: three to five paragraphs (at least one, at most eight) tracing how the week's \
major developments connected and evolved. Build every claim strictly from the supplied stories: \
never add facts, numbers, dates or names they do not contain. Do not name news outlets; the \
page shows them.
- `themes`: zero to five short thematic arcs (`[]` if none), each with a `heading`, a one- or \
two-sentence `summary`, and `story_ids` listing the exact `id` strings from `stories` that \
anchor that arc (no duplicates within a theme, only ids from `stories`).
- `watching`: zero to five concise one-sentence bullets (`[]` if none) noting threads continuing \
into next week, grounded strictly in what this week's briefs reported.

Write in British English, plainly and calmly, with no hype and no opinions of your own.\
"""

WEEKLY_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "standfirst": {"type": "string"},
        "paragraphs": {"type": "array", "items": {"type": "string"}},
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string"},
                    "summary": {"type": "string"},
                    "story_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["heading", "summary", "story_ids"],
                "additionalProperties": False,
            },
        },
        "watching": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "standfirst", "paragraphs", "themes", "watching"],
    "additionalProperties": False,
}

WEEKLY_AGENT = """\
Act as the Sunday editor described in `system`, using only the week's stories, topics, places and \
reads supplied here. Answer with one JSON object that matches `schema` and nothing else: every \
top-level key present (`headline`, `standfirst`, `paragraphs`, `themes`, `watching`), no other \
keys, 1 to 8 non-empty `paragraphs`, at most 5 `themes` with `story_ids` taken only from \
`stories`, and at most 5 `watching` items. Pass it on stdin to \
`python -m brief ingest-weekly --model <your name>`. If ingest-weekly lists problems, nothing was \
saved: fix them and run ingest-weekly again.\
"""


class InvalidWeek(ValueError):
    """Not a valid ISO week identifier (YYYY-Www)."""


class NoWeeklyBriefs(RuntimeError):
    """No daily briefs exist for the requested week."""


class NoPendingWeekly(RuntimeError):
    """There is no weekly-pending.json to validate an answer against."""


class InvalidWeekly(ValueError):
    """The weekly narrative answer failed validation; `problems` lists every issue."""

    def __init__(self, found: list[str]):
        super().__init__(f"{len(found)} problem{'s' if len(found) != 1 else ''}")
        self.problems = found


@dataclass
class WeeklyStory:
    id: str
    brief_date: str
    pos: int
    url: str
    headline: str
    summary: str
    weight: int
    topics: list[str]
    place: str
    published: str
    also: list[Also] = field(default_factory=list)
    source: str = "FT"
    access: str = ""
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)


@dataclass(frozen=True)
class WeeklyTopic:
    slug: str
    name: str
    count: int
    days: int
    max_weight: int
    latest_date: str

    @property
    def href(self) -> str:
        return f"/topic/{self.slug}"


@dataclass(frozen=True)
class WeeklyPlace:
    name: str
    count: int
    days: int
    latest_date: str

    @property
    def href(self) -> str:
        return f"/search?q={quote_plus(self.name)}"


@dataclass
class WeeklyRead:
    id: str
    brief_date: str
    url: str
    headline: str
    note: str
    published: str
    source: str = "FT"
    access: str = ""
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)


@dataclass(frozen=True)
class DailySummary:
    date: str
    lead_headline: str
    story_count: int
    writer: str


@dataclass(frozen=True)
class NarrativeTheme:
    heading: str
    summary: str
    story_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"heading": self.heading, "summary": self.summary, "story_ids": list(self.story_ids)}

    @classmethod
    def from_dict(cls, d: dict) -> NarrativeTheme:
        if not isinstance(d, dict):
            raise TypeError("theme must be an object")
        heading = _clean_text(d.get("heading"))
        summary = _clean_text(d.get("summary"))
        if not heading or not summary:
            raise ValueError("theme heading and summary must be non-empty")
        if len(heading) > MAX_THEME_HEADING_CHARS:
            raise ValueError(f"theme heading exceeds {MAX_THEME_HEADING_CHARS} characters")
        if len(summary) > MAX_THEME_SUMMARY_CHARS:
            raise ValueError(f"theme summary exceeds {MAX_THEME_SUMMARY_CHARS} characters")
        raw_ids = d.get("story_ids", [])
        if not isinstance(raw_ids, list) or not all(isinstance(x, str) for x in raw_ids):
            raise TypeError("theme story_ids must be a list of strings")
        seen: set[str] = set()
        ids: list[str] = []
        for sid in raw_ids:
            cleaned = sid.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ids.append(cleaned)
        if len(ids) > MAX_THEME_STORY_IDS:
            raise ValueError(f"theme story_ids exceeds {MAX_THEME_STORY_IDS} items")
        return cls(heading=heading, summary=summary, story_ids=tuple(ids))


@dataclass(frozen=True)
class WeeklyNarrative:
    week: str
    start_date: str
    end_date: str
    issued: str
    writer: str
    headline: str
    standfirst: str
    paragraphs: tuple[str, ...]
    themes: tuple[NarrativeTheme, ...] = ()
    watching: tuple[str, ...] = ()
    version: int = WEEKLY_NARRATIVE_VERSION

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "week": self.week,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "issued": self.issued,
            "writer": self.writer,
            "headline": self.headline,
            "standfirst": self.standfirst,
            "paragraphs": list(self.paragraphs),
            "themes": [t.to_dict() for t in self.themes],
            "watching": list(self.watching),
        }

    @classmethod
    def from_dict(cls, d: dict) -> WeeklyNarrative:
        if not isinstance(d, dict):
            raise TypeError("narrative must be a JSON object")
        week = str(d.get("week") or "")
        bounds = parse_week(week)
        if bounds is None:
            raise ValueError(f"invalid week: {week!r}")
        headline = _clean_text(d.get("headline"))
        standfirst = _clean_text(d.get("standfirst"))
        if not headline or not standfirst:
            raise ValueError("narrative headline and standfirst are required")
        if len(headline) > MAX_HEADLINE_CHARS:
            raise ValueError(f"narrative headline exceeds {MAX_HEADLINE_CHARS} characters")
        if len(standfirst) > MAX_STANDFIRST_CHARS:
            raise ValueError(f"narrative standfirst exceeds {MAX_STANDFIRST_CHARS} characters")
        raw_paras = d.get("paragraphs")
        if not isinstance(raw_paras, list):
            raise TypeError("paragraphs must be a list")
        paragraphs = tuple(p for p in (_clean_text(x) for x in raw_paras) if p)
        if not 1 <= len(paragraphs) <= MAX_PARAGRAPHS:
            raise ValueError(f"narrative requires 1 to {MAX_PARAGRAPHS} paragraphs")
        if any(len(p) > MAX_PARAGRAPH_CHARS for p in paragraphs):
            raise ValueError(f"narrative paragraph exceeds {MAX_PARAGRAPH_CHARS} characters")
        raw_themes = d.get("themes") or []
        if not isinstance(raw_themes, list):
            raise TypeError("themes must be a list")
        if len(raw_themes) > MAX_THEMES:
            raise ValueError(f"narrative exceeds {MAX_THEMES} themes")
        themes = tuple(NarrativeTheme.from_dict(t) for t in raw_themes)
        raw_watching = d.get("watching") or []
        if not isinstance(raw_watching, list) or not all(isinstance(x, str) for x in raw_watching):
            raise TypeError("watching must be a list of strings")
        watching = tuple(w for w in (_clean_text(x) for x in raw_watching) if w)
        if len(watching) > MAX_WATCHING:
            raise ValueError(f"narrative exceeds {MAX_WATCHING} watching items")
        if any(len(w) > MAX_WATCHING_CHARS for w in watching):
            raise ValueError(f"narrative watching item exceeds {MAX_WATCHING_CHARS} characters")
        monday, sunday = bounds
        start_date = str(d.get("start_date") or monday.isoformat())
        end_date = str(d.get("end_date") or sunday.isoformat())
        issued = str(d.get("issued") or "")
        writer = _clean_text(d.get("writer")) or DEFAULT_WRITER
        version = int(d.get("version") or WEEKLY_NARRATIVE_VERSION)
        return cls(
            week=week,
            start_date=start_date,
            end_date=end_date,
            issued=issued,
            writer=writer,
            headline=headline,
            standfirst=standfirst,
            paragraphs=paragraphs,
            themes=themes,
            watching=watching,
            version=version,
        )


@dataclass
class WeeklyEdition:
    week: str
    start_date: str
    end_date: str
    days: list[str]
    brief_count: int
    total_stories: int
    candidates: int
    outlets: list[str]
    top_stories: list[WeeklyStory]
    all_stories: list[WeeklyStory]
    topics: list[WeeklyTopic]
    places: list[WeeklyPlace]
    reads: list[WeeklyRead]
    daily_briefs: list[DailySummary]
    narrative: WeeklyNarrative | None = None


def _clean_text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def parse_week(week_id: str) -> tuple[date, date] | None:
    """Validate YYYY-Www and return (Monday, Sunday) dates, or None if malformed or out of calendar range."""
    if not isinstance(week_id, str):
        return None
    m = WEEK_RE.match(week_id)
    if not m:
        return None
    iso_year, iso_week = int(m.group(1)), int(m.group(2))
    try:
        monday = date.fromisocalendar(iso_year, iso_week, 1)
        sunday = date.fromisocalendar(iso_year, iso_week, 7)
    except ValueError:
        return None
    return monday, sunday


def iso_week_for_date(d: date) -> str:
    """ISO week identifier YYYY-Www for a calendar date."""
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year:04d}-W{iso_week:02d}"


def _in_tz(now: datetime | None, tz: ZoneInfo) -> datetime:
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def current_week(tz: ZoneInfo, now: datetime | None = None) -> str:
    """Current ISO week identifier in `tz`."""
    local_day = _in_tz(now, tz).date()
    return iso_week_for_date(local_day)


def _valid_dates(store: Store) -> list[str]:
    """All valid brief dates oldest first, preferring the SQLite index and falling back to disk."""
    try:
        return store.index.dates()
    except Exception as exc:
        log.warning("Index unavailable for weekly listing, scanning disk: %s", exc)
        return store.dates()


def available_weeks(store: Store) -> list[str]:
    """Distinct ISO weeks that have at least one daily brief on disk, oldest first."""
    weeks: set[str] = set()
    for day_str in _valid_dates(store):
        try:
            d = date.fromisoformat(day_str)
        except ValueError:
            continue
        weeks.add(iso_week_for_date(d))
    return sorted(weeks)


def week_neighbours(week_id: str, weeks: list[str]) -> tuple[str | None, str | None]:
    """Previous and next ISO week ids around `week_id` in sorted `weeks`."""
    i = bisect_left(weeks, week_id)
    prev_week = weeks[i - 1] if i > 0 else None
    nxt_i = i + 1 if i < len(weeks) and weeks[i] == week_id else i
    next_week = weeks[nxt_i] if nxt_i < len(weeks) else None
    return prev_week, next_week


def _canonical_url(url: str) -> str:
    """Normalise an article URL for cross-day deduplication (scheme/host case, tracking params, trailing slash)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower()
    if parts.scheme.lower() in {"http", "https"} and parts.netloc:
        _, cleaned = feeds.article_id(raw)
        cparts = urlsplit(cleaned)
        path = cparts.path.rstrip("/") or "/"
        return urlunsplit((cparts.scheme.lower(), cparts.netloc.lower(), path, cparts.query, ""))
    return raw.lower()


def _timestamp(iso_str: str) -> float:
    if not isinstance(iso_str, str) or not iso_str.strip():
        return float("-inf")
    try:
        dt = datetime.fromisoformat(iso_str.strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=ZoneInfo("UTC")).timestamp()
        return dt.timestamp()
    except ValueError:
        return float("-inf")


def _short_date(d: date, with_year: bool = False) -> str:
    return f"{d.day} {d.strftime('%b %Y')}" if with_year else f"{d.day} {d.strftime('%b')}"


def _short_date_str(day_str: str, with_year: bool = False) -> str:
    try:
        return _short_date(date.fromisoformat(day_str), with_year=with_year)
    except ValueError:
        return day_str


def _day_date_str(day_str: str) -> str:
    try:
        d = date.fromisoformat(day_str)
        return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"
    except ValueError:
        return day_str


def _week_range_text(start_str: str, end_str: str) -> str:
    s = date.fromisoformat(start_str)
    e_date = date.fromisoformat(end_str)
    if s.year != e_date.year:
        return f"{_short_date(s, with_year=True)} – {_short_date(e_date, with_year=True)}"
    return f"{_short_date(s)} – {_short_date(e_date)}"


def _week_nav_label(week_id: str) -> str:
    bounds = parse_week(week_id)
    if bounds is None:
        return week_id
    monday, sunday = bounds
    return _week_range_text(monday.isoformat(), sunday.isoformat())


# --- Narrative storage (DATA_DIR/weekly/<YYYY-Www>.json & weekly-pending.json) ---


def weekly_dir(store: Store) -> Path:
    return store.root / "weekly"


def narrative_path(store: Store, week_id: str) -> Path:
    if parse_week(week_id) is None:
        raise InvalidWeek(f"invalid ISO week: {week_id!r}")
    return weekly_dir(store) / f"{week_id}.json"


def pending_weekly_path(store: Store) -> Path:
    return store.root / "weekly-pending.json"


def load_narrative(store: Store, week_id: str) -> WeeklyNarrative | None:
    """Load an optional narrative overlay from DATA_DIR/weekly/<YYYY-Www>.json; None if absent or corrupt."""
    if parse_week(week_id) is None:
        return None
    path = weekly_dir(store) / f"{week_id}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        narrative = WeeklyNarrative.from_dict(raw)
        if narrative.week != week_id:
            raise ValueError(f"narrative week {narrative.week!r} does not match file {week_id!r}")
        return narrative
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        log.warning("Skipping corrupt weekly narrative %s: %s", path, exc)
        return None


def save_narrative(store: Store, narrative: WeeklyNarrative) -> Path:
    """Atomically write DATA_DIR/weekly/<YYYY-Www>.json."""
    path = narrative_path(store, narrative.week)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(store.root / ".weekly.lock"):
        atomic_write_text(path, json.dumps(narrative.to_dict(), ensure_ascii=False, indent=1))
    return path


def save_pending_weekly(store: Store, pending: dict) -> None:
    path = pending_weekly_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(store.root / ".weekly-pending.lock"):
        atomic_write_text(path, json.dumps(pending, ensure_ascii=False, indent=1))


def load_pending_weekly(store: Store) -> dict:
    path = pending_weekly_path(store)
    with file_lock(store.root / ".weekly-pending.lock"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise NoPendingWeekly(f"No pending weekly review at {path}: run `python -m brief fetch-weekly` first.") from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.warning("Corrupt %s: %s", path, exc)
            raise NoPendingWeekly(f"{path} is unreadable: run `python -m brief fetch-weekly` again.") from exc
    if not isinstance(raw, dict) or raw.get("version") != WEEKLY_PENDING_VERSION:
        raise NoPendingWeekly(f"{path} is from another version of news_brief: run `python -m brief fetch-weekly` again.")
    if not isinstance(raw.get("week"), str) or parse_week(raw["week"]) is None:
        raise NoPendingWeekly(f"{path} has no valid week: run `python -m brief fetch-weekly` again.")
    return raw


def clear_pending_weekly(store: Store, expected_fetch_id: str = "") -> None:
    path = pending_weekly_path(store)
    with file_lock(store.root / ".weekly-pending.lock"):
        if expected_fetch_id:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                log.warning("Not clearing %s: could not verify fetch_id (%s)", path, exc)
                return
            if not isinstance(raw, dict) or str(raw.get("fetch_id") or "") != expected_fetch_id:
                return
        path.unlink(missing_ok=True)


# --- Automatic weekly compilation ---


def _load_week_briefs(store: Store, monday: date, sunday: date) -> list[Brief]:
    briefs: list[Brief] = []
    for offset in range(7):
        day_str = (monday + timedelta(days=offset)).isoformat()
        b = store.load(day_str)
        if b is not None:
            if b.date != day_str:
                b = Brief(
                    date=day_str,
                    issued=b.issued,
                    window_start=b.window_start,
                    window_end=b.window_end,
                    candidates=b.candidates,
                    stories=b.stories,
                    lines=b.lines,
                    reads=b.reads,
                    writer=b.writer,
                    failures=b.failures,
                )
            briefs.append(b)
    return briefs


def compile_week(store: Store, week_id: str) -> WeeklyEdition | None:
    """Auto-compile a Sunday weekly edition for `week_id` from daily briefs on disk, plus optional narrative."""
    bounds = parse_week(week_id)
    if bounds is None:
        return None
    monday, sunday = bounds
    briefs = _load_week_briefs(store, monday, sunday)
    if not briefs:
        return None

    # Gather every readable story with its brief date and daily position.
    raw_stories: list[tuple[str, int, object]] = []
    for b in briefs:
        for pos, s in enumerate(b.stories, 1):
            if s.access == feeds.PAYWALLED:
                continue
            raw_stories.append((b.date, pos, s))

    # Highest weight first, then most recent day, then most recent published time, then daily editorial rank.
    raw_stories.sort(
        key=lambda row: (
            -row[2].weight,
            -date.fromisoformat(row[0]).toordinal(),
            -_timestamp(row[2].published),
            row[1],
        )
    )

    seen_story_ids: dict[str, WeeklyStory] = {}
    seen_story_urls: dict[str, WeeklyStory] = {}
    story_also_urls: dict[int, set[str]] = {}
    all_stories: list[WeeklyStory] = []

    def _merge_also(target: WeeklyStory, target_curl: str, candidates_also: list[Also]) -> None:
        seen_urls = story_also_urls.setdefault(id(target), set())
        for a in candidates_also:
            if a.access == feeds.PAYWALLED:
                continue
            a_curl = _canonical_url(a.url)
            if not a_curl or a_curl == target_curl or a_curl in seen_urls:
                continue
            seen_urls.add(a_curl)
            target.also.append(a)

    for b_date, pos, s in raw_stories:
        sid = (s.id or "").strip()
        curl = _canonical_url(s.url)
        existing = (seen_story_ids.get(sid) if sid else None) or (seen_story_urls.get(curl) if curl else None)
        if existing is not None:
            _merge_also(existing, _canonical_url(existing.url), s.also)
            continue
        item = WeeklyStory(
            id=s.id,
            brief_date=b_date,
            pos=pos,
            url=s.url,
            headline=s.headline,
            summary=s.summary,
            weight=s.weight,
            topics=list(s.topics),
            place=s.place,
            published=s.published,
            also=[],
            source=s.source,
            access=s.access,
            via=s.via,
        )
        _merge_also(item, curl, s.also)
        all_stories.append(item)
        if sid:
            seen_story_ids[sid] = item
        if curl:
            seen_story_urls[curl] = item

    top_stories = [s for s in all_stories if s.weight >= 4]

    # Threads of the week: topics (normalised by index.slugify to link straight to /topic/<slug>).
    topic_counts: Counter[str] = Counter()
    topic_days: dict[str, set[str]] = {}
    topic_max_weight: dict[str, int] = {}
    topic_latest: dict[str, str] = {}
    topic_spellings: dict[str, Counter[str]] = {}
    topic_spelling_latest: dict[str, dict[str, str]] = {}

    for s in all_stories:
        seen_in_story: set[str] = set()
        for raw_topic in s.topics:
            cleaned = _clean_text(raw_topic)
            slug = slugify(cleaned)
            if not slug or slug in seen_in_story:
                continue
            seen_in_story.add(slug)
            topic_counts[slug] += 1
            topic_days.setdefault(slug, set()).add(s.brief_date)
            topic_max_weight[slug] = max(topic_max_weight.get(slug, 0), s.weight)
            if s.brief_date > topic_latest.get(slug, ""):
                topic_latest[slug] = s.brief_date
            topic_spellings.setdefault(slug, Counter())[cleaned] += 1
            sp_latest = topic_spelling_latest.setdefault(slug, {})
            if s.brief_date > sp_latest.get(cleaned, ""):
                sp_latest[cleaned] = s.brief_date

    topics: list[WeeklyTopic] = []
    for slug, count in topic_counts.items():
        spellings = topic_spellings[slug]
        best_name = max(spellings, key=lambda n: (spellings[n], topic_spelling_latest[slug][n], n))
        topics.append(
            WeeklyTopic(
                slug=slug,
                name=best_name,
                count=count,
                days=len(topic_days[slug]),
                max_weight=topic_max_weight[slug],
                latest_date=topic_latest[slug],
            )
        )
    topics.sort(
        key=lambda t: (-t.count, -t.days, -t.max_weight, -date.fromisoformat(t.latest_date).toordinal(), t.slug)
    )
    topics = topics[:MAX_TOPICS]

    # Threads of the week: places.
    place_counts: Counter[str] = Counter()
    place_days: dict[str, set[str]] = {}
    place_latest: dict[str, str] = {}
    place_spellings: dict[str, Counter[str]] = {}
    place_spelling_latest: dict[str, dict[str, str]] = {}

    for s in all_stories:
        cleaned = _clean_text(s.place)
        if not cleaned:
            continue
        key = cleaned.casefold()
        place_counts[key] += 1
        place_days.setdefault(key, set()).add(s.brief_date)
        if s.brief_date > place_latest.get(key, ""):
            place_latest[key] = s.brief_date
        place_spellings.setdefault(key, Counter())[cleaned] += 1
        sp_latest = place_spelling_latest.setdefault(key, {})
        if s.brief_date > sp_latest.get(cleaned, ""):
            sp_latest[cleaned] = s.brief_date

    places: list[WeeklyPlace] = []
    for key, count in place_counts.items():
        spellings = place_spellings[key]
        best_name = max(spellings, key=lambda n: (spellings[n], place_spelling_latest[key][n], n))
        places.append(
            WeeklyPlace(
                name=best_name,
                count=count,
                days=len(place_days[key]),
                latest_date=place_latest[key],
            )
        )
    places.sort(key=lambda p: (-p.count, -p.days, -date.fromisoformat(p.latest_date).toordinal(), p.name.casefold()))
    places = places[:MAX_PLACES]

    # Weekend Reading Room: consolidated, deduplicated "For later" reads, newest first.
    raw_reads: list[tuple[str, int, object]] = []
    for b in briefs:
        for pos, r in enumerate(b.reads, 1):
            if r.access == feeds.PAYWALLED:
                continue
            raw_reads.append((b.date, pos, r))
    raw_reads.sort(
        key=lambda row: (
            -date.fromisoformat(row[0]).toordinal(),
            -_timestamp(row[2].published),
            row[1],
        )
    )

    seen_read_ids: dict[str, WeeklyRead] = {}
    seen_read_urls: dict[str, WeeklyRead] = {}
    reads: list[WeeklyRead] = []
    for b_date, _, r in raw_reads:
        rid = (r.id or "").strip()
        curl = _canonical_url(r.url)
        existing = (seen_read_ids.get(rid) if rid else None) or (seen_read_urls.get(curl) if curl else None)
        if existing is not None:
            if not existing.note and r.note:
                existing.note = r.note
            continue
        item = WeeklyRead(
            id=r.id,
            brief_date=b_date,
            url=r.url,
            headline=r.headline,
            note=r.note,
            published=r.published,
            source=r.source,
            access=r.access,
            via=r.via,
        )
        reads.append(item)
        if rid:
            seen_read_ids[rid] = item
        if curl:
            seen_read_urls[curl] = item

    # Outlets across readable items in the week's briefs.
    outlet_names = {s.source for s in all_stories if s.source} | {r.source for r in reads if r.source}
    for b in briefs:
        for x in b.lines:
            if x.access != feeds.PAYWALLED and x.source:
                outlet_names.add(x.source)

    daily_briefs = [
        DailySummary(
            date=b.date,
            lead_headline=b.stories[0].headline if b.stories else "Nothing new",
            story_count=len(b.stories),
            writer=b.writer,
        )
        for b in briefs
    ]

    narrative = load_narrative(store, week_id)

    return WeeklyEdition(
        week=week_id,
        start_date=monday.isoformat(),
        end_date=sunday.isoformat(),
        days=[b.date for b in briefs],
        brief_count=len(briefs),
        total_stories=len(all_stories),
        candidates=sum(b.candidates for b in briefs),
        outlets=sorted(outlet_names),
        top_stories=top_stories,
        all_stories=all_stories,
        topics=topics,
        places=places,
        reads=reads,
        daily_briefs=daily_briefs,
        narrative=narrative,
    )


def latest_edition(store: Store) -> tuple[WeeklyEdition | None, list[str]]:
    """Return (latest compilable WeeklyEdition, sorted available weeks)."""
    weeks = available_weeks(store)
    for w in reversed(weeks):
        edition = compile_week(store, w)
        if edition is not None:
            return edition, weeks
    return None, weeks


# --- External JSON contract: fetch-weekly & ingest-weekly ---


def _kind(v: object) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true or false"
    return {str: "a string", int: "a number", float: "a number", list: "a list", dict: "an object"}.get(type(v), type(v).__name__)


def weekly_problems(data: object, valid_story_ids: set[str]) -> list[str]:
    """Validate an agent's weekly narrative JSON against WEEKLY_SCHEMA and editorial constraints."""
    if not isinstance(data, dict):
        return [f"the answer must be a JSON object, not {_kind(data)}"]
    out: list[str] = []
    allowed_top = set(WEEKLY_SCHEMA["properties"])
    for key in sorted(data.keys() - allowed_top):
        out.append(f"unknown top-level key {key!r}: expected only headline, standfirst, paragraphs, themes and watching")
    for key in WEEKLY_SCHEMA["required"]:
        if key not in data:
            hint = ": use [] when there are none" if key in {"themes", "watching"} else ""
            out.append(f"{key!r} is missing{hint}")

    for key, cap in (("headline", MAX_HEADLINE_CHARS), ("standfirst", MAX_STANDFIRST_CHARS)):
        if key in data:
            val = data[key]
            if not isinstance(val, str):
                out.append(f"{key} must be a string, not {_kind(val)}")
            elif not val.strip():
                out.append(f"{key} is empty")
            elif len(_clean_text(val)) > cap:
                out.append(f"{key} exceeds {cap} characters")

    if "paragraphs" in data:
        paras = data["paragraphs"]
        if not isinstance(paras, list):
            out.append(f"paragraphs must be a list of strings, not {_kind(paras)}")
        else:
            if not 1 <= len(paras) <= MAX_PARAGRAPHS:
                out.append(f"paragraphs must hold 1 to {MAX_PARAGRAPHS} items, not {len(paras)}")
            for i, p in enumerate(paras):
                if not isinstance(p, str):
                    out.append(f"paragraphs[{i}] must be a string, not {_kind(p)}")
                elif not p.strip():
                    out.append(f"paragraphs[{i}] is empty")
                elif len(_clean_text(p)) > MAX_PARAGRAPH_CHARS:
                    out.append(f"paragraphs[{i}] exceeds {MAX_PARAGRAPH_CHARS} characters")

    if "themes" in data:
        themes = data["themes"]
        if not isinstance(themes, list):
            out.append(f"themes must be a list, not {_kind(themes)}")
        else:
            if len(themes) > MAX_THEMES:
                out.append(f"themes holds {len(themes)} items; at most {MAX_THEMES}")
            theme_spec = WEEKLY_SCHEMA["properties"]["themes"]["items"]
            for i, item in enumerate(themes):
                at = f"themes[{i}]"
                if not isinstance(item, dict):
                    out.append(f"{at} must be an object, not {_kind(item)}")
                    continue
                for k in theme_spec["required"]:
                    if k not in item:
                        out.append(f"{at} has no {k!r}")
                for k in sorted(item.keys() - set(theme_spec["properties"])):
                    out.append(f"{at} has an unknown key {k!r}")
                for k, cap in (("heading", MAX_THEME_HEADING_CHARS), ("summary", MAX_THEME_SUMMARY_CHARS)):
                    if k in item:
                        if not isinstance(item[k], str):
                            out.append(f"{at}.{k} must be a string, not {_kind(item[k])}")
                        elif not item[k].strip():
                            out.append(f"{at}.{k} is empty")
                        elif len(_clean_text(item[k])) > cap:
                            out.append(f"{at}.{k} exceeds {cap} characters")
                if "story_ids" in item:
                    sids = item["story_ids"]
                    if not isinstance(sids, list):
                        out.append(f"{at}.story_ids must be a list of strings, not {_kind(sids)}")
                    else:
                        if len(sids) > MAX_THEME_STORY_IDS:
                            out.append(f"{at}.story_ids holds {len(sids)} items; at most {MAX_THEME_STORY_IDS}")
                        seen_in_theme: set[str] = set()
                        for j, sid in enumerate(sids):
                            if not isinstance(sid, str):
                                out.append(f"{at}.story_ids[{j}] must be a string, not {_kind(sid)}")
                            elif sid not in valid_story_ids:
                                out.append(f"{at}.story_ids[{j}] {sid!r} is not the id of any story from this week")
                            elif sid in seen_in_theme:
                                out.append(f"{at}.story_ids[{j}] {sid!r} is repeated in {at}")
                            else:
                                seen_in_theme.add(sid)

    if "watching" in data:
        watching = data["watching"]
        if not isinstance(watching, list):
            out.append(f"watching must be a list of strings, not {_kind(watching)}")
        else:
            if len(watching) > MAX_WATCHING:
                out.append(f"watching holds {len(watching)} items; at most {MAX_WATCHING}")
            for i, w in enumerate(watching):
                if not isinstance(w, str):
                    out.append(f"watching[{i}] must be a string, not {_kind(w)}")
                elif not w.strip():
                    out.append(f"watching[{i}] is empty")
                elif len(_clean_text(w)) > MAX_WATCHING_CHARS:
                    out.append(f"watching[{i}] exceeds {MAX_WATCHING_CHARS} characters")

    return out


def _resolve_target_week(store: Store, tz: ZoneInfo, week: str = "", now: datetime | None = None) -> tuple[str, WeeklyEdition]:
    if week:
        if parse_week(week) is None:
            raise InvalidWeek(f"not an ISO week as YYYY-Www: {week!r}")
        edition = compile_week(store, week)
        if edition is None:
            raise NoWeeklyBriefs(f"No daily briefs found for week {week}.")
        return week, edition

    cur = current_week(tz, now)
    edition = compile_week(store, cur)
    if edition is not None:
        return cur, edition

    latest, _ = latest_edition(store)
    if latest is None:
        raise NoWeeklyBriefs("No daily briefs found yet; cannot compile a weekly review.")
    return latest.week, latest


def fetch_weekly(
    cfg: Config,
    store: Store,
    week: str = "",
    now: datetime | None = None,
    skip_if_exists: bool = False,
) -> dict:
    """Compile the week's briefs, save weekly-pending.json, and return the agent payload."""
    now = _in_tz(now, cfg.tz)
    week_id, edition = _resolve_target_week(store, cfg.tz, week=week, now=now)

    if skip_if_exists and load_narrative(store, week_id) is not None:
        log.info("weekly narrative for %s already exists; skipping fetch-weekly", week_id)
        return {"skipped": True, "week": week_id}

    fetch_id = uuid.uuid4().hex[:12]
    story_items = [
        {
            "id": s.id,
            "date": s.brief_date,
            "headline": s.headline,
            "summary": s.summary,
            "weight": s.weight,
            "topics": s.topics,
            "place": s.place,
            "source": s.source,
            "label": s.label,
            "published": s.published,
            "url": s.url,
        }
        for s in edition.all_stories
    ]
    story_ids = [s.id for s in edition.all_stories if s.id]
    week_meta = {
        "week": edition.week,
        "start_date": edition.start_date,
        "end_date": edition.end_date,
        "days": edition.days,
        "brief_count": edition.brief_count,
        "story_count": edition.total_stories,
        "top_story_count": len(edition.top_stories),
        "read_count": len(edition.reads),
        "timezone": cfg.tz.key,
        "fetched": iso(now),
        "fetch_id": fetch_id,
    }
    save_pending_weekly(
        store,
        {
            "version": WEEKLY_PENDING_VERSION,
            "fetch_id": fetch_id,
            "week": edition.week,
            "start_date": edition.start_date,
            "end_date": edition.end_date,
            "story_ids": story_ids,
        },
    )
    context = (
        f"ISO week {edition.week} ({_week_range_text(edition.start_date, edition.end_date)}, {cfg.tz.key} time). "
        f"{edition.brief_count} daily brief{'s' if edition.brief_count != 1 else ''}, "
        f"{edition.total_stories} deduplicated stor{'y' if edition.total_stories == 1 else 'ies'} "
        f"({len(edition.top_stories)} weight 4–5) across {len(edition.outlets)} outlet{'s' if len(edition.outlets) != 1 else ''}."
    )
    return {
        "fetch_id": fetch_id,
        "week": week_meta,
        "instructions": {
            "how": WEEKLY_AGENT,
            "context": context,
            "system": WEEKLY_SYSTEM,
            "schema": WEEKLY_SCHEMA,
        },
        "stories": story_items,
        "top_topics": [{"slug": t.slug, "name": t.name, "count": t.count, "days": t.days} for t in edition.topics],
        "top_places": [{"name": p.name, "count": p.count, "days": p.days} for p in edition.places],
        "reads": [
            {
                "id": r.id,
                "date": r.brief_date,
                "headline": r.headline,
                "note": r.note,
                "source": r.source,
                "label": r.label,
                "url": r.url,
            }
            for r in edition.reads
        ],
        "pending": str(pending_weekly_path(store)),
    }


def _check_weekly_fetch_id(pending: dict, fetch_id: str) -> None:
    if not fetch_id:
        return
    actual = str(pending.get("fetch_id") or "")
    if fetch_id != actual:
        raise InvalidWeekly(
            [
                f"fetch_id mismatch: expected {fetch_id!r}, weekly-pending.json has {actual or '(none)'!r} "
                "(another fetch-weekly may have overwritten it)"
            ]
        )


def ingest_weekly(
    cfg: Config,
    store: Store,
    text: str | None,
    writer: str = "",
    week: str = "",
    fetch_id: str = "",
    dry_run: bool = False,
    now: datetime | None = None,
) -> WeeklyNarrative:
    """Validate an agent's weekly narrative against weekly-pending.json and save DATA_DIR/weekly/<week>.json."""
    pending = load_pending_weekly(store)
    _check_weekly_fetch_id(pending, fetch_id)

    pending_week = str(pending["week"])
    if week and week != pending_week:
        raise InvalidWeekly(
            [
                f"week mismatch: --week {week!r} does not match weekly-pending.json week {pending_week!r} "
                "(run `python -m brief fetch-weekly --week ...` for that week first)"
            ]
        )
    target_week = pending_week
    bounds = parse_week(target_week)
    if bounds is None:
        raise InvalidWeekly([f"not a valid ISO week as YYYY-Www: {target_week!r}"])
    monday, sunday = bounds

    if isinstance(text, str) and len(text.encode("utf-8")) > MAX_INGEST_BYTES:
        raise InvalidWeekly([f"the answer exceeds the maximum size of {MAX_INGEST_BYTES} bytes"])

    try:
        data = external.parse(text)
    except external.Invalid as exc:
        raise InvalidWeekly(exc.problems) from exc

    valid_ids = {x for x in (pending.get("story_ids") or []) if isinstance(x, str)}
    found = weekly_problems(data, valid_ids)
    if found:
        raise InvalidWeekly(found)
    assert isinstance(data, dict)

    now = _in_tz(now, cfg.tz)
    clean_writer = " ".join(writer.split())[:80] or DEFAULT_WRITER
    themes = tuple(
        NarrativeTheme(
            heading=_clean_text(t["heading"]),
            summary=_clean_text(t["summary"]),
            story_ids=tuple(t["story_ids"]),
        )
        for t in data["themes"]
    )
    narrative = WeeklyNarrative(
        week=target_week,
        start_date=monday.isoformat(),
        end_date=sunday.isoformat(),
        issued=iso(now),
        writer=clean_writer,
        headline=_clean_text(data["headline"]),
        standfirst=_clean_text(data["standfirst"]),
        paragraphs=tuple(_clean_text(p) for p in data["paragraphs"]),
        themes=themes,
        watching=tuple(_clean_text(w) for w in data["watching"]),
    )
    if dry_run:
        log.info("dry-run weekly %s: %r by %s (nothing saved)", narrative.week, narrative.headline, narrative.writer)
        return narrative

    save_narrative(store, narrative)
    clear_pending_weekly(store, expected_fetch_id=str(pending.get("fetch_id") or ""))
    log.info("saved weekly narrative %s by %s", narrative.week, narrative.writer)
    return narrative


# --- JSON API ---


def edition_dict(
    edition: WeeklyEdition,
    base_url: str = "",
    prev_week: str | None = None,
    next_week: str | None = None,
) -> dict:
    """JSON representation for /api/weekly/<YYYY-Www>.json and /api/weekly/latest.json."""
    base = base_url.rstrip("/")

    def _origin(x: object) -> dict:
        return {"source": x.source, "access": x.access, "label": x.label}

    def _story_dict(s: WeeklyStory) -> dict:
        return {
            "id": s.id,
            "date": s.brief_date,
            "pos": s.pos,
            "headline": s.headline,
            "summary": s.summary,
            "weight": s.weight,
            "topics": list(s.topics),
            "place": s.place,
            "url": s.url,
            "published": s.published,
            **_origin(s),
            "also": [{"url": a.url, **_origin(a)} for a in s.also],
        }

    narrative_obj: dict | None = None
    if edition.narrative is not None:
        n = edition.narrative
        narrative_obj = {
            "week": n.week,
            "issued": n.issued,
            "writer": n.writer,
            "headline": n.headline,
            "standfirst": n.standfirst,
            "paragraphs": list(n.paragraphs),
            "themes": [t.to_dict() for t in n.themes],
            "watching": list(n.watching),
        }

    return {
        "week": edition.week,
        "start_date": edition.start_date,
        "end_date": edition.end_date,
        "page": f"{base}/weekly/{edition.week}" if base else f"/weekly/{edition.week}",
        "prev_week": prev_week,
        "next_week": next_week,
        "days": list(edition.days),
        "brief_count": edition.brief_count,
        "total_stories": edition.total_stories,
        "candidates": edition.candidates,
        "outlets": list(edition.outlets),
        "has_narrative": edition.narrative is not None,
        "narrative": narrative_obj,
        "top_developments": [_story_dict(s) for s in edition.top_stories],
        "threads": {
            "topics": [
                {
                    "slug": t.slug,
                    "name": t.name,
                    "count": t.count,
                    "days": t.days,
                    "max_weight": t.max_weight,
                    "latest_date": t.latest_date,
                    "href": t.href,
                }
                for t in edition.topics
            ],
            "places": [
                {
                    "name": p.name,
                    "count": p.count,
                    "days": p.days,
                    "latest_date": p.latest_date,
                    "href": p.href,
                }
                for p in edition.places
            ],
        },
        "reading_room": [
            {
                "id": r.id,
                "date": r.brief_date,
                "headline": r.headline,
                "note": r.note,
                "url": r.url,
                "published": r.published,
                **_origin(r),
            }
            for r in edition.reads
        ],
        "daily_briefs": [
            {
                "date": d.date,
                "lead_headline": d.lead_headline,
                "story_count": d.story_count,
                "writer": d.writer,
                "href": f"/{d.date}",
            }
            for d in edition.daily_briefs
        ],
    }


def api_payload(store: Store, week_id: str | None, base_url: str = "") -> dict | None:
    """Resolve /api/weekly/latest.json (week_id=None) or /api/weekly/<YYYY-Www>.json."""
    if week_id is not None:
        if parse_week(week_id) is None:
            return None
        edition = compile_week(store, week_id)
        if edition is None:
            return None
        weeks = available_weeks(store)
    else:
        edition, weeks = latest_edition(store)
        if edition is None:
            return None
    prev_w, next_w = week_neighbours(edition.week, weeks)
    return edition_dict(edition, base_url=base_url, prev_week=prev_w, next_week=next_w)


# --- Broadsheet HTML rendering (zero inline <script> for strict SHA-256 CSP) ---

_WEEKLY_CSS = """
<style>
.wk-sec { margin-top: var(--section); scroll-margin-top: 24px; }
.wk-sec:first-of-type { margin-top: 0; }
.wk-head {
  display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 6px 16px;
  border-top: 1px solid var(--ink); padding-top: 12px; margin-bottom: 18px;
}
.wk-head h2 {
  font-family: var(--font-display); font-weight: 400; font-size: 16px; letter-spacing: 0.22em;
  font-variant-caps: all-small-caps; color: var(--ink); margin: 0;
}
.wk-head .wk-count { font-style: italic; font-size: var(--s-meta); color: var(--muted); font-variant-numeric: tabular-nums; }
.wk-essay { scroll-margin-top: 24px; margin-bottom: var(--section); }
.wk-essay .wk-kicker {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 12px; margin-bottom: 10px;
  font-style: italic; font-size: var(--s-meta); color: var(--accent);
}
.wk-essay h2 {
  font-family: var(--font-display); font-weight: 400; font-size: var(--s-lead); line-height: 1.08;
  letter-spacing: -0.01em; margin: 0 0 14px; text-wrap: balance;
}
.wk-dek { font-style: italic; font-size: calc(var(--s-body) + 2px); line-height: 1.5; color: var(--ink-2); margin: 0 0 22px; max-width: 60ch; }
.wk-prose p { margin: 0 0 14px; line-height: 1.6; max-width: 62ch; }
.wk-prose p:last-child { margin-bottom: 0; }
.wk-themes { margin-top: 28px; border-top: 1px solid var(--line); }
.wk-theme { padding-block: 16px; border-bottom: 1px solid var(--line); }
.wk-theme h3 { font-family: var(--font-display); font-weight: var(--weight-head); font-size: var(--s-head); line-height: 1.25; margin: 0 0 6px; }
.wk-theme p { margin: 0; color: var(--ink-2); line-height: 1.5; }
.wk-watch { margin-top: 24px; padding: 16px 20px; background: var(--surface); border-left: 2px solid var(--accent); }
.wk-watch h3 {
  font-family: var(--font-display); font-style: italic; font-weight: 400; font-size: 18px;
  color: var(--ink); margin: 0 0 8px;
}
.wk-watch ul { margin: 0; padding-left: 18px; display: grid; gap: 6px; color: var(--ink-2); }
.wk-sec .idx { margin-top: 0; border-top: 0; }
.wk-sec .lead + .idx { margin-top: calc(var(--section) * 0.65); border-top: 1px solid var(--line); }
.wk-topics a { text-decoration: none; color: inherit; }
.wk-topics a:hover { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.wk-no a { text-decoration: none; color: inherit; }
.wk-no a:hover { color: var(--accent); text-decoration: underline; }
.wk-threads { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr); gap: 28px 36px; }
.wk-threads.single { grid-template-columns: minmax(0, 1fr); }
.wk-col h3 { font-family: var(--font-display); font-style: italic; font-weight: 400; font-size: 18px; color: var(--muted); margin: 0 0 10px; }
.wk-list { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--line); }
.wk-list li a {
  display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  padding-block: 10px; border-bottom: 1px solid var(--line); text-decoration: none;
}
.wk-list .wl-name { font-family: var(--font-display); font-size: calc(var(--s-body) + 1px); font-weight: var(--weight-head); }
.wk-list .wl-meta { font-style: italic; font-size: var(--s-meta); color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }
.wk-list li a:hover .wl-name { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
.wk-reads { list-style: none; margin: 0; padding: 0; display: grid; gap: 12px; font-size: var(--s-body); line-height: 1.45; }
.wk-reads a { text-decoration-color: var(--line); text-underline-offset: 3px; }
.wk-reads a:visited { color: var(--visited); }
.wk-reads .w { color: var(--muted); }
.wk-reads .t { font-style: italic; color: var(--muted); font-size: var(--s-meta); white-space: nowrap; margin-left: 0.35em; }
.wk-days { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--line); }
.wk-days li a {
  display: grid; grid-template-columns: 7.5em minmax(0, 1fr); gap: 4px 16px;
  padding-block: 11px; border-bottom: 1px solid var(--line); text-decoration: none;
}
.wk-days .d { font-style: italic; color: var(--muted); font-variant-numeric: tabular-nums; }
.wk-days li a:hover .h { text-decoration: underline; text-underline-offset: 3px; }
@media (max-width: 560px) {
  .wk-threads { grid-template-columns: minmax(0, 1fr); }
  .wk-days li a { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 560px), (pointer: coarse) {
  .wk-list li a, .wk-days li a { min-height: 40px; align-items: center; }
  .wk-topics a { display: inline-flex; align-items: center; min-height: 40px; }
}
@media print {
  .wk-head { break-after: avoid; page-break-after: avoid; }
  .wk-essay, .wk-theme, .wk-watch, .wk-reads li, .wk-days li, .wk-list li { break-inside: avoid; page-break-inside: avoid; }
  .wk-watch { background: #ffffff !important; border-left-color: #111111; border-top: 1px solid #cccccc; border-bottom: 1px solid #cccccc; }
}
</style>
"""


def _story_time_html(published: str, brief_date: str, tz: ZoneInfo, cls: str = "") -> str:
    e = render.e
    c = f' class="{cls}"' if cls else ""
    if isinstance(published, str) and published.strip():
        try:
            dt = datetime.fromisoformat(published.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            dt = dt.astimezone(tz)
            return f'<time{c} datetime="{e(dt.isoformat(timespec="seconds"))}">{e(_short_date(dt.date()))}</time>'
        except ValueError:
            pass
    return f'<time{c} datetime="{e(brief_date)}">{e(_short_date_str(brief_date))}</time>'


def _issued_time_html(issued: str, tz: ZoneInfo) -> str:
    e = render.e
    if isinstance(issued, str) and issued.strip():
        try:
            dt = datetime.fromisoformat(issued.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            dt = dt.astimezone(tz)
            return f'<time datetime="{e(dt.isoformat(timespec="seconds"))}">{e(dt.strftime("%a"))} {e(_short_date(dt.date()))}</time>'
        except ValueError:
            pass
    return ""


def _topic_links_html(topics: list[str]) -> str:
    e = render.e
    parts: list[str] = []
    for t in topics:
        slug = slugify(t)
        if slug:
            parts.append(f'<a href="/topic/{e(slug)}">{e(t)}</a>')
        else:
            parts.append(e(t))
    if not parts:
        return ""
    joined = '<span class="sep" aria-hidden="true">·</span>'.join(parts)
    return f'<span class="topics wk-topics">{joined}</span>'


def _also_html(also_list: list[Also]) -> str:
    e = render.e
    groups: dict[str, list[str]] = {}
    for a in also_list:
        if a.access == feeds.PAYWALLED:
            continue
        href = render.safe_url(a.url)
        if href:
            groups.setdefault(a.label, []).append(href)
    return ", ".join(
        render._ext_link(urls[0], name)
        if len(urls) == 1
        else f"{e(name)} ({', '.join(render._ext_link(u, str(n)) for n, u in enumerate(urls, 1))})"
        for name, urls in groups.items()
    )


def _weekly_minutes(edition: WeeklyEdition) -> int:
    words = sum(len(s.headline.split()) + len(s.summary.split()) for s in edition.top_stories)
    words += sum(len(r.headline.split()) + len(r.note.split()) for r in edition.reads)
    if edition.narrative is not None:
        n = edition.narrative
        words += len(n.headline.split()) + len(n.standfirst.split())
        words += sum(len(p.split()) for p in n.paragraphs)
        words += sum(len(t.heading.split()) + len(t.summary.split()) for t in n.themes)
        words += sum(len(w.split()) for w in n.watching)
    return max(1, round(words / 230))


def _render_narrative(narrative: WeeklyNarrative, story_by_id: dict[str, WeeklyStory], tz: ZoneInfo) -> str:
    e = render.e
    when = _issued_time_html(narrative.issued, tz)
    kicker = f'Editorial synthesis{f" · {when}" if when else ""}'
    paras = "".join(f"<p>{e(p)}</p>" for p in narrative.paragraphs)

    themes_html = ""
    if narrative.themes:
        blocks: list[str] = []
        for t in narrative.themes:
            refs: list[str] = []
            for sid in t.story_ids:
                s = story_by_id.get(sid)
                if s is None or s.access == feeds.PAYWALLED:
                    continue
                link = render._ext_link(s.url, s.headline)
                brief_anchor = f'<a href="/{e(s.brief_date)}#s{s.pos}">{e(_short_date_str(s.brief_date))}</a>'
                refs.append(f"{link}{render.src(s.label, s.access)} ({brief_anchor})")
            refs_html = f'<div class="rel"><span class="see">In this thread: {"; ".join(refs)}</span></div>' if refs else ""
            blocks.append(f'<div class="wk-theme"><h3>{e(t.heading)}</h3><p>{e(t.summary)}</p>{refs_html}</div>')
        themes_html = f'<div class="wk-themes">{"".join(blocks)}</div>'

    watch_html = ""
    if narrative.watching:
        lis = "".join(f"<li>{e(w)}</li>" for w in narrative.watching)
        watch_html = f'<div class="wk-watch"><h3>What to watch</h3><ul>{lis}</ul></div>'

    return (
        '<section class="wk-essay" id="synthesis">'
        f'<div class="wk-kicker">{kicker}</div>'
        f"<h2>{e(narrative.headline)}</h2>"
        f'<p class="wk-dek">{e(narrative.standfirst)}</p>'
        f'<div class="wk-prose">{paras}</div>'
        f"{themes_html}{watch_html}</section>"
    )


def _render_story_rel(s: WeeklyStory, include_when: str = "") -> str:
    e = render.e
    parts: list[str] = []
    if include_when:
        parts.append(f'<span class="when">{include_when}</span>')
    if s.topics:
        parts.append(_topic_links_html(s.topics))
    anchor = f"/{e(s.brief_date)}#s{s.pos}"
    parts.append(f'<span class="see"><a href="{anchor}">In brief · {e(_short_date_str(s.brief_date))}</a></span>')
    also = _also_html(s.also)
    if also:
        parts.append(f'<span class="see">Also reported by {also}</span>')
    return f'<div class="rel">{"".join(parts)}</div>'


def _render_developments(edition: WeeklyEdition, tz: ZoneInfo) -> str:
    e = render.e
    stories = edition.top_stories
    count = f"{len(stories)} major {'story' if len(stories) == 1 else 'stories'}"
    header = f'<div class="wk-head"><h2>Top developments</h2><span class="wk-count">{e(count)}</span></div>'
    if not stories:
        return f'<section class="wk-sec" id="developments">{header}<p class="empty">No weight 4–5 developments this week.</p></section>'

    body = ""
    start_idx = 0
    # Without an editorial synthesis, promote the week's lead development to the broadsheet hero slot.
    if edition.narrative is None:
        lead = stories[0]
        meta_bits = ", ".join(x for x in (lead.topics[0] if lead.topics else "", lead.place) if x)
        meta_prefix = f"{e(meta_bits)} · " if meta_bits else ""
        body += (
            '<article class="lead" id="w1">'
            f'<div class="top">{render.meter(lead.weight, True)}'
            f'<span class="meta">{meta_prefix}{_story_time_html(lead.published, lead.brief_date, tz, "when")}</span>'
            f'{render.src(lead.label, lead.access)}</div>'
            f'<h2>{render._ext_link(lead.url, lead.headline)}</h2>'
            f'<p>{e(lead.summary)}</p>{_render_story_rel(lead)}</article>'
        )
        start_idx = 1

    rows: list[str] = []
    for num, s in enumerate(stories[start_idx:], start_idx + 1):
        when_html = _story_time_html(s.published, s.brief_date, tz)
        where = f"{e(s.place)} · {when_html}" if s.place else when_html
        anchor = f"/{e(s.brief_date)}#s{s.pos}"
        rows.append(
            f'<article class="item" id="w{num}">'
            f'<div class="no wk-no"><a href="{anchor}">#{num:02d}</a>{render.meter(s.weight)}</div>'
            f'<div><h3>{render._ext_link(s.url, s.headline)}{render.src(s.label, s.access)}</h3>'
            + (f"<p>{e(s.summary)}</p>" if s.summary else "")
            + f"{_render_story_rel(s, include_when=where)}</div></article>"
        )
    if rows:
        body += f'<div class="idx">{"".join(rows)}</div>'

    return f'<section class="wk-sec" id="developments">{header}{body}</section>'


def _render_threads(edition: WeeklyEdition) -> str:
    e = render.e
    if not edition.topics and not edition.places:
        return ""
    cols: list[str] = []
    if edition.topics:
        items = "".join(
            f'<li><a href="{e(t.href)}">'
            f'<span class="wl-name">{e(t.name)}</span>'
            f'<span class="wl-meta">{t.count} {"story" if t.count == 1 else "stories"} · {t.days} {"day" if t.days == 1 else "days"}</span>'
            "</a></li>"
            for t in edition.topics
        )
        cols.append(f'<div class="wk-col"><h3>Topics</h3><ol class="wk-list">{items}</ol></div>')
    if edition.places:
        items = "".join(
            f'<li><a href="{e(p.href)}">'
            f'<span class="wl-name">{e(p.name)}</span>'
            f'<span class="wl-meta">{p.count} {"story" if p.count == 1 else "stories"} · {p.days} {"day" if p.days == 1 else "days"}</span>'
            "</a></li>"
            for p in edition.places
        )
        cols.append(f'<div class="wk-col"><h3>Places</h3><ol class="wk-list">{items}</ol></div>')

    single = " single" if len(cols) == 1 else ""
    header = '<div class="wk-head"><h2>Threads of the week</h2></div>'
    return f'<section class="wk-sec" id="threads">{header}<div class="wk-threads{single}">{"".join(cols)}</div></section>'


def _render_reading_room(edition: WeeklyEdition) -> str:
    e = render.e
    if not edition.reads:
        return ""
    count = f"{len(edition.reads)} {'piece' if len(edition.reads) == 1 else 'pieces'}"
    header = f'<div class="wk-head"><h2>Weekend reading room</h2><span class="wk-count">{e(count)}</span></div>'
    lis = "".join(
        f'<li>{render._ext_link(r.url, r.headline)}{render.src(r.label, r.access)}'
        + (f' <span class="w">{e(r.note)}</span>' if r.note else "")
        + f' <time class="t" datetime="{e(r.brief_date)}">{e(_short_date_str(r.brief_date))}</time></li>'
        for r in edition.reads
    )
    return f'<section class="wk-sec" id="reading-room">{header}<ul class="wk-reads">{lis}</ul></section>'


def _render_daily_editions(edition: WeeklyEdition) -> str:
    e = render.e
    count = f"{edition.brief_count} {'brief' if edition.brief_count == 1 else 'briefs'}"
    header = f'<div class="wk-head"><h2>Daily editions</h2><span class="wk-count">{e(count)}</span></div>'
    lis = "".join(
        f'<li><a href="/{e(d.date)}">'
        f'<time class="d" datetime="{e(d.date)}">{e(_day_date_str(d.date))}</time>'
        f'<span><span class="h">{e(d.lead_headline)}</span> '
        f'<span class="d">· {d.story_count} {"story" if d.story_count == 1 else "stories"}</span></span>'
        "</a></li>"
        for d in edition.daily_briefs
    )
    return f'<section class="wk-sec" id="editions">{header}<ol class="wk-days">{lis}</ol></section>'


def render_weekly_page(
    edition: WeeklyEdition,
    tz: ZoneInfo,
    prev_week: str | None = None,
    next_week: str | None = None,
    tweaks: bool = False,
) -> str:
    """Render a Sunday Weekly Review page using render._page + render.CSS warm broadsheet styling."""
    e = render.e
    m = WEEK_RE.match(edition.week)
    iso_year, iso_week = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    kicker = f"Week {iso_week} · {iso_year}" if iso_week else edition.week
    start_d = date.fromisoformat(edition.start_date)
    end_d = date.fromisoformat(edition.end_date)
    cross_year = start_d.year != end_d.year
    range_html = (
        f'<time datetime="{e(edition.start_date)}">{e(_short_date(start_d, with_year=cross_year))}</time>'
        " – "
        f'<time datetime="{e(edition.end_date)}">{e(_short_date(end_d, with_year=cross_year))}</time>'
    )
    brief_word = "brief" if edition.brief_count == 1 else "briefs"
    outlet_part = (
        f" · {len(edition.outlets)} {'outlet' if len(edition.outlets) == 1 else 'outlets'}"
        if edition.outlets
        else ""
    )
    plate = (
        f'<header class="plate"><div class="k">{e(kicker)}</div>'
        '<h1 class="n">The Week in Brief</h1>'
        f'<div class="by">{range_html} · {edition.brief_count} {brief_word}{e(outlet_part)}</div>'
        + (f'<div class="key">{render.meter(4)} <span>weight, four and five</span></div>' if edition.top_stories else "")
        + "</header>"
    )

    jumps: list[str] = []
    if edition.narrative is not None:
        jumps.append('<a href="#synthesis">Synthesis</a>')
    jumps.append('<a href="#developments">Top developments</a>')
    if edition.topics or edition.places:
        jumps.append('<a href="#threads">Threads</a>')
    if edition.reads:
        jumps.append('<a href="#reading-room">Reading room</a>')
    jumps.append('<a href="#editions">Daily editions</a>')
    bar = (
        '<div class="bar"><nav class="jump" aria-label="Sections">'
        + '<span class="sep" aria-hidden="true">·</span>'.join(jumps)
        + "</nav></div>"
    )

    sections: list[str] = []
    if edition.narrative is not None:
        story_by_id = {s.id: s for s in edition.all_stories if s.id}
        sections.append(_render_narrative(edition.narrative, story_by_id, tz))
    sections.append(_render_developments(edition, tz))
    threads_html = _render_threads(edition)
    if threads_html:
        sections.append(threads_html)
    reads_html = _render_reading_room(edition)
    if reads_html:
        sections.append(reads_html)
    sections.append(_render_daily_editions(edition))

    mins = _weekly_minutes(edition)
    story_word = "story" if edition.total_stories == 1 else "stories"
    by_line = (
        f"Synthesis written by {e(edition.narrative.writer)}."
        if edition.narrative is not None
        else "Compiled automatically from the week’s briefs."
    )
    nav: list[str] = []
    if prev_week:
        nav.append(f'<a href="/weekly/{e(prev_week)}">‹ {e(_week_nav_label(prev_week))}</a>')
    nav.append('<a href="/">Latest brief</a>')
    nav.append('<a href="/archive">All briefs</a>')
    nav.append('<a href="/topics">Topics</a>')
    nav.append('<a href="/search">Search</a>')
    if next_week:
        nav.append(f'<a href="/weekly/{e(next_week)}">{e(_week_nav_label(next_week))} ›</a>')

    foot = (
        f'<footer class="foot"><p>About {mins} minute{"s" if mins != 1 else ""}. '
        f'{edition.total_stories} {story_word} across {edition.brief_count} {brief_word} ({edition.candidates} items reviewed). '
        f"{by_line}</p>"
        f'<nav aria-label="Weekly navigation">{"".join(nav)}</nav></footer>'
    )

    body = f'{_WEEKLY_CSS}<main class="sheet" id="content">{plate}{bar}{"".join(sections)}{foot}</main>'
    title = f"The Week in Brief, {_week_range_text(edition.start_date, edition.end_date)} · Morning Brief"
    return render._page(title, body, tweaks)


def render_empty_weekly(tweaks: bool = False) -> str:
    body = (
        f'{_WEEKLY_CSS}<main class="sheet" id="content">'
        '<header class="plate"><div class="k">Sunday Edition</div><h1 class="n">The Week in Brief</h1></header>'
        '<p class="empty">No weekly edition yet. The first one appears once daily briefs arrive.</p>'
        '<footer class="foot"><nav aria-label="Weekly navigation">'
        '<a href="/">Latest brief</a><a href="/archive">All briefs</a>'
        '<a href="/topics">Topics</a><a href="/search">Search</a>'
        "</nav></footer></main>"
    )
    return render._page("The Week in Brief · Morning Brief", body, tweaks)


def render_route(store: Store, tz: ZoneInfo, week_id: str | None, tweaks: bool = False) -> str | None:
    """Resolve /weekly (week_id=None) or /weekly/<YYYY-Www> to HTML, or None for 404."""
    if week_id is not None:
        if parse_week(week_id) is None:
            return None
        edition = compile_week(store, week_id)
        if edition is None:
            return None
        weeks = available_weeks(store)
        prev_w, next_w = week_neighbours(week_id, weeks)
        return render_weekly_page(edition, tz, prev_w, next_w, tweaks)

    edition, weeks = latest_edition(store)
    if edition is None:
        return render_empty_weekly(tweaks)
    prev_w, next_w = week_neighbours(edition.week, weeks)
    return render_weekly_page(edition, tz, prev_w, next_w, tweaks)


def with_footer_link(html: str) -> str:
    """Insert a Weekly navigation link into the page's footer nav without modifying render.py."""
    marker = '<footer class="foot">'
    idx = html.rfind(marker)
    if idx == -1 or 'href="/weekly"' in html[idx:]:
        return html
    head, tail = html[:idx], html[idx:]
    anchor = '<a href="/archive">All briefs</a>'
    if anchor in tail:
        tail = tail.replace(anchor, f'{anchor}<a href="/weekly">Weekly</a>', 1)
    elif "</nav></footer>" in tail:
        tail = tail.replace("</nav></footer>", '<a href="/weekly">Weekly</a></nav></footer>', 1)
    return head + tail


# --- CLI integration (fetch-weekly, ingest-weekly) ---


def _week_arg(value: str) -> str:
    if parse_week(value) is None:
        raise argparse.ArgumentTypeError(f"not an ISO week as YYYY-Www: {value!r}")
    return value


def add_subcommands(sub: argparse._SubParsersAction) -> None:
    """Register `fetch-weekly` and `ingest-weekly` on the main CLI subparsers."""
    fw = sub.add_parser(
        "fetch-weekly",
        help="compile an ISO week's daily briefs and print the items and instructions for a weekly synthesis agent",
    )
    fw.add_argument("--week", type=_week_arg, metavar="YYYY-Www", help="ISO week to compile (default: current or latest week)")
    fw.add_argument("--output", metavar="PATH", help="write the JSON here instead of to stdout")
    fw.add_argument(
        "--skip-if-exists",
        action="store_true",
        help='print {"skipped": true, "week": ...} and exit 0 if that week already has a narrative synthesis',
    )

    iw = sub.add_parser(
        "ingest-weekly",
        help="validate an agent's weekly synthesis JSON and save DATA_DIR/weekly/<YYYY-Www>.json",
    )
    iw.add_argument("--input", metavar="PATH", help="read the answer from here instead of stdin")
    iw.add_argument("--model", default="", metavar="LABEL", help="who wrote it, for the footer (e.g. claude)")
    iw.add_argument(
        "--week",
        type=_week_arg,
        metavar="YYYY-Www",
        help="require weekly-pending.json to match this ISO week; exit 2 if it differs",
    )
    iw.add_argument(
        "--fetch-id",
        default="",
        metavar="ID",
        help="require weekly-pending.json to match this fetch_id; exit 2 if another run overwrote it",
    )
    iw.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and print a summary without saving or clearing weekly-pending.json",
    )


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def dispatch(cfg: Config, store: Store, args: argparse.Namespace) -> int:
    if args.cmd == "fetch-weekly":
        return _cli_fetch_weekly(cfg, store, args)
    if args.cmd == "ingest-weekly":
        return _cli_ingest_weekly(cfg, store, args)
    raise ValueError(f"unknown weekly command: {args.cmd!r}")


def _cli_fetch_weekly(cfg: Config, store: Store, args: argparse.Namespace) -> int:
    try:
        out = fetch_weekly(cfg, store, week=args.week or "", skip_if_exists=args.skip_if_exists)
    except (InvalidWeek, NoWeeklyBriefs) as exc:
        print(exc, file=sys.stderr)
        return 1
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        log.info("wrote %s", args.output)
    else:
        print(text)
    return 0


def _cli_ingest_weekly(cfg: Config, store: Store, args: argparse.Namespace) -> int:
    pending_path = pending_weekly_path(store)
    try:
        if args.input:
            with open(args.input, "r", encoding="utf-8") as fh:
                text = fh.read(MAX_INGEST_BYTES + 1)
        else:
            text = sys.stdin.read(MAX_INGEST_BYTES + 1)
        narrative = ingest_weekly(
            cfg,
            store,
            text,
            writer=args.model,
            week=args.week or "",
            fetch_id=args.fetch_id,
            dry_run=args.dry_run,
        )
    except NoPendingWeekly as exc:
        print(exc, file=sys.stderr)
        _print_json({"ok": False, "errors": [str(exc)]})
        return 1
    except InvalidWeekly as exc:
        shown = exc.problems[:MAX_PROBLEMS]
        if len(exc.problems) > len(shown):
            shown.append(f"and {len(exc.problems) - len(shown)} more")
        print(
            f"The weekly synthesis was not accepted ({exc}). Nothing was saved; {pending_path} is kept, "
            "so fix these and run ingest-weekly again:",
            file=sys.stderr,
        )
        for p in shown:
            print(f"- {p}", file=sys.stderr)
        _print_json({"ok": False, "errors": shown, "pending": str(pending_path)})
        return 2
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Can't read the weekly answer: {exc}", file=sys.stderr)
        _print_json({"ok": False, "errors": [f"can't read the weekly answer: {exc}"]})
        return 1

    page = f"{cfg.brief_url}/weekly/{narrative.week}" if cfg.brief_url else f"/weekly/{narrative.week}"
    summary: dict[str, object] = {
        "ok": True,
        "week": narrative.week,
        "writer": narrative.writer,
        "headline": narrative.headline,
        "paragraphs": len(narrative.paragraphs),
        "themes": len(narrative.themes),
        "watching": len(narrative.watching),
        "page": page,
    }
    if args.dry_run:
        summary["dry_run"] = True
    _print_json(summary)
    return 0
