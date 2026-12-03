"""Synced reading list store (DATA_DIR/saved.json), broadsheet /saved page,
HTTP API handlers (/api/saved*), Obsidian vault clip exporter, and `saved` CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from . import feeds
from .config import Config
from .index import slugify
from .model import Brief
from .store import _DATE, Store, _write, file_lock

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_REQUEST_BYTES = 16 * 1024  # 16 KiB hard ceiling for JSON mutations
MAX_ITEMS = 2000
MAX_ID_LEN = 64
MAX_URL_LEN = 2048
MAX_HEADLINE_LEN = 500
MAX_SUMMARY_LEN = 2000
MAX_SOURCE_LEN = 100
MAX_VIA_LEN = 100
MAX_TOPICS = 10
MAX_TOPIC_LEN = 80

VALID_KINDS = frozenset({"story", "read", "line"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_YAML_BARE_SLUG = re.compile(r"^[a-z0-9-]+$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ValidationError(ValueError):
    """Input failed schema, URL, or size validation."""


class PayloadTooLargeError(ValueError):
    """HTTP request body exceeded MAX_REQUEST_BYTES."""


def _clean_text(value: object, field_name: str, max_len: int, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = " ".join(_CTRL_RE.sub(" ", value).split())
    else:
        raise ValidationError(f"{field_name} must be a string")
    if required and not text:
        raise ValidationError(f"{field_name} is required")
    if len(text) > max_len:
        raise ValidationError(f"{field_name} exceeds maximum length of {max_len} characters")
    return text


def _normalize_authority(netloc: str, scheme: str) -> str:
    """Lowercase host[:port] and drop default port (80 for http, 443 for https)."""
    parts = urlsplit(f"{scheme}://{netloc}")
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    host_fmt = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return host_fmt
    return f"{host_fmt}:{port}"


def canonical_url(raw: object) -> str:
    """Validate and canonicalise an http(s) URL; raise ValidationError on unsafe/malformed input."""
    if not isinstance(raw, str):
        raise ValidationError("url must be a string")
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError("url is required")
    if len(cleaned) > MAX_URL_LEN:
        raise ValidationError(f"url exceeds maximum length of {MAX_URL_LEN} characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in cleaned):
        raise ValidationError("url contains disallowed control or whitespace characters")
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise ValidationError("url is malformed") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        raise ValidationError("url must use http or https with a host")
    if parts.username or parts.password:
        raise ValidationError("url must not contain credentials")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValidationError("url must include a valid host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValidationError("url has an invalid port") from exc
    host_fmt = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host_fmt
    else:
        netloc = f"{host_fmt}:{port}"
    normalised = urlunsplit((scheme, netloc, parts.path, parts.query, ""))
    _, clean = feeds.article_id(normalised)
    return clean


def canonical_id(url: str) -> str:
    """Deterministic URL-safe 16-char hex identifier derived from a canonical URL."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _normalise_id(raw: object, canon_url: str) -> str:
    if isinstance(raw, str):
        candidate = raw.strip()
        if candidate and _SAFE_ID_RE.match(candidate) and ".." not in candidate:
            return candidate
    return canonical_id(canon_url)


def _normalise_topics(raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("topics must be a list of strings")
    if len(raw) > MAX_TOPICS:
        raise ValidationError(f"topics cannot have more than {MAX_TOPICS} entries")
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        topic = _clean_text(entry, "topic", MAX_TOPIC_LEN)
        if not topic:
            continue
        key = topic.lower()
        if key not in seen:
            seen.add(key)
            out.append(topic)
    return out


def _normalise_brief_date(raw: object) -> str:
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise ValidationError("brief_date must be a YYYY-MM-DD string")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if not _DATE.match(cleaned):
        raise ValidationError(f"brief_date must be YYYY-MM-DD, got {cleaned!r}")
    try:
        return date.fromisoformat(cleaned).isoformat()
    except ValueError as exc:
        raise ValidationError(f"brief_date is not a valid calendar date: {cleaned!r}") from exc


def _normalise_kind(raw: object) -> str:
    if raw is None or raw == "":
        return "story"
    if not isinstance(raw, str):
        raise ValidationError("kind must be a string")
    kind = raw.strip().lower()
    if kind not in VALID_KINDS:
        raise ValidationError(f"kind must be one of {', '.join(sorted(VALID_KINDS))}")
    return kind


def _normalise_saved_at(raw: object) -> str:
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            pass
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class SavedItem:
    id: str
    url: str
    headline: str
    summary: str = ""
    source: str = ""
    via: str = ""
    brief_date: str = ""
    kind: str = "story"
    topics: list[str] = field(default_factory=list)
    saved_at: str = ""
    archived: bool = False

    @property
    def label(self) -> str:
        return self.via or self.source

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "headline": self.headline,
            "summary": self.summary,
            "source": self.source,
            "via": self.via,
            "brief_date": self.brief_date,
            "kind": self.kind,
            "topics": list(self.topics),
            "saved_at": self.saved_at,
            "archived": self.archived,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any], *, now: str | None = None) -> "SavedItem":
        if not isinstance(data, dict):
            raise ValidationError("payload must be a JSON object")
        url = canonical_url(data.get("url"))
        headline = _clean_text(data.get("headline"), "headline", MAX_HEADLINE_LEN, required=True)
        summary = _clean_text(data.get("summary"), "summary", MAX_SUMMARY_LEN)
        source = _clean_text(data.get("source"), "source", MAX_SOURCE_LEN)
        via = _clean_text(data.get("via"), "via", MAX_VIA_LEN)
        brief_date = _normalise_brief_date(data.get("brief_date"))
        kind = _normalise_kind(data.get("kind"))
        topics = _normalise_topics(data.get("topics"))
        archived_raw = data.get("archived", False)
        if not isinstance(archived_raw, bool):
            raise ValidationError("archived must be a boolean")
        item_id = _normalise_id(data.get("id"), url)
        saved_at = now or _normalise_saved_at(data.get("saved_at"))
        return cls(
            id=item_id,
            url=url,
            headline=headline,
            summary=summary,
            source=source,
            via=via,
            brief_date=brief_date,
            kind=kind,
            topics=topics,
            saved_at=saved_at,
            archived=archived_raw,
        )


def _sort_items(items: list[SavedItem]) -> list[SavedItem]:
    return sorted(items, key=lambda x: (x.saved_at, x.id), reverse=True)


class SavedStore:
    """Concurrency-safe reading list persisted atomically at DATA_DIR/saved.json."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "saved.json"
        self._lock_path = self.root / ".saved.lock"

    def _read_unlocked(self) -> list[SavedItem]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.warning("Skipping corrupt saved reading list %s: %s", self.path, exc)
            return []
        if isinstance(raw, dict):
            entries = raw.get("items")
        elif isinstance(raw, list):
            entries = raw
        else:
            log.warning("Skipping invalid saved reading list %s: unexpected root type", self.path)
            return []
        if not isinstance(entries, list):
            log.warning("Skipping invalid saved reading list %s: items is not a list", self.path)
            return []

        items: list[SavedItem] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                item = SavedItem.from_payload(entry)
            except ValidationError as exc:
                log.warning("Skipping invalid saved item in %s: %s", self.path, exc)
                continue
            if item.id in seen_ids or item.url in seen_urls:
                continue
            seen_ids.add(item.id)
            seen_urls.add(item.url)
            items.append(item)
        return _sort_items(items)

    def _write_unlocked(self, items: list[SavedItem]) -> None:
        ordered = _sort_items(items)
        payload = {"version": SCHEMA_VERSION, "items": [i.to_dict() for i in ordered]}
        _write(self.path, json.dumps(payload, ensure_ascii=False, indent=1))

    def list(self, status: str = "all") -> list[SavedItem]:
        """Return saved items newest first; status is 'all', 'active', or 'archived'."""
        with file_lock(self._lock_path):
            items = self._read_unlocked()
        if status == "active":
            return [i for i in items if not i.archived]
        if status == "archived":
            return [i for i in items if i.archived]
        return items

    def get(self, key: str) -> SavedItem | None:
        target = key.strip()
        if not target:
            return None
        target_url = ""
        try:
            target_url = canonical_url(target)
        except ValidationError:
            pass
        with file_lock(self._lock_path):
            for item in self._read_unlocked():
                if item.id == target or (target_url and item.url == target_url):
                    return item
        return None

    def add(self, payload: dict[str, Any]) -> tuple[SavedItem, bool]:
        """Validate and upsert a bookmark, deduplicating by canonical URL or ID.

        Returns (item, created).
        """
        if not isinstance(payload, dict):
            raise ValidationError("payload must be a JSON object")
        explicit_archived = "archived" in payload
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        incoming = SavedItem.from_payload(payload, now=now_iso)

        with file_lock(self._lock_path):
            items = self._read_unlocked()
            match_idx: int | None = None
            for idx, existing in enumerate(items):
                if existing.url == incoming.url or existing.id == incoming.id:
                    match_idx = idx
                    break

            if match_idx is not None:
                existing = items[match_idx]
                archived = incoming.archived if explicit_archived else False
                # Re-activating an archived item moves it to the top with a fresh timestamp.
                saved_at = now_iso if (existing.archived and not archived) else existing.saved_at
                updated = SavedItem(
                    id=existing.id,
                    url=incoming.url,
                    headline=incoming.headline or existing.headline,
                    summary=incoming.summary if "summary" in payload else existing.summary,
                    source=incoming.source or existing.source,
                    via=incoming.via if "via" in payload else existing.via,
                    brief_date=incoming.brief_date or existing.brief_date,
                    kind=incoming.kind if "kind" in payload else existing.kind,
                    topics=incoming.topics if "topics" in payload else existing.topics,
                    saved_at=saved_at,
                    archived=archived,
                )
                items[match_idx] = updated
                self._write_unlocked(items)
                return updated, False

            if len(items) >= MAX_ITEMS:
                raise ValidationError(f"reading list limit reached ({MAX_ITEMS} items)")
            items.append(incoming)
            self._write_unlocked(items)
            return incoming, True

    def set_archived(self, key: str, archived: bool = True) -> SavedItem | None:
        if not isinstance(archived, bool):
            raise ValidationError("archived must be a boolean")
        target = key.strip()
        if not target:
            return None
        target_url = ""
        try:
            target_url = canonical_url(target)
        except ValidationError:
            pass
        with file_lock(self._lock_path):
            items = self._read_unlocked()
            for idx, item in enumerate(items):
                if item.id == target or (target_url and item.url == target_url):
                    updated = SavedItem(
                        id=item.id,
                        url=item.url,
                        headline=item.headline,
                        summary=item.summary,
                        source=item.source,
                        via=item.via,
                        brief_date=item.brief_date,
                        kind=item.kind,
                        topics=list(item.topics),
                        saved_at=item.saved_at,
                        archived=archived,
                    )
                    items[idx] = updated
                    self._write_unlocked(items)
                    return updated
        return None

    def remove(self, key: str) -> SavedItem | None:
        target = key.strip()
        if not target:
            return None
        target_url = ""
        try:
            target_url = canonical_url(target)
        except ValidationError:
            pass
        with file_lock(self._lock_path):
            items = self._read_unlocked()
            for idx, item in enumerate(items):
                if item.id == target or (target_url and item.url == target_url):
                    removed = items.pop(idx)
                    self._write_unlocked(items)
                    return removed
        return None


# --- Obsidian Markdown formatting & vault clip export ---


def obsidian_slug(text: str) -> str:
    """Normalise text into a deterministic lowercase-kebab-case slug."""
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _yaml_topic_list(topics: list[str]) -> str:
    slugs: list[str] = []
    for t in topics:
        s = obsidian_slug(t) or slugify(t)
        if s and s not in slugs:
            slugs.append(s)
    if not slugs:
        return "[]"
    rendered = [s if _YAML_BARE_SLUG.match(s) else _yaml_scalar(s) for s in slugs]
    return "[" + ", ".join(rendered) + "]"


def _md_escape(text: str) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", text).split())
    return cleaned.replace("[", "\\[").replace("]", "\\]")


def _short_date(day_str: str, with_year: bool = False) -> str:
    try:
        d = date.fromisoformat(day_str)
        return f"{d.day} {d.strftime('%b %Y')}" if with_year else f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return day_str


def _safe_md_url(url: str) -> str:
    try:
        return canonical_url(url)
    except ValidationError:
        return ""


def _when_local(published: str, tz: ZoneInfo) -> str:
    try:
        return datetime.fromisoformat(published).astimezone(tz).strftime("%a %H:%M")
    except ValueError:
        return published


def format_item_markdown(item: SavedItem) -> str:
    """Render one saved bookmark as an Obsidian note with YAML frontmatter."""
    note_date = item.brief_date or (item.saved_at[:10] if len(item.saved_at) >= 10 else "")
    status = "archived" if item.archived else "active"
    safe_link = _safe_md_url(item.url)
    fm = [
        "---",
        f"title: {_yaml_scalar(item.headline)}",
        "type: reference",
        f"status: {status}",
        f"topic: {_yaml_topic_list(item.topics)}",
    ]
    if note_date:
        fm.append(f"date: {note_date}")
    fm.append("source: news-brief")
    if item.label:
        fm.append(f"outlet: {_yaml_scalar(item.label)}")
    if safe_link:
        fm.append(f"url: {_yaml_scalar(safe_link)}")
    fm.append("---")

    body = ["\n".join(fm), f"# {_md_escape(item.headline)}"]
    if item.summary:
        body.append(item.summary)

    meta_lines: list[str] = []
    if safe_link:
        link_label = _md_escape(item.label) if item.label else safe_link
        meta_lines.append(f"- **Source:** [{link_label}]({safe_link})")
    elif item.label:
        meta_lines.append(f"- **Source:** {item.label}")
    if item.brief_date:
        meta_lines.append(f"- **Brief:** {_short_date(item.brief_date, with_year=True)}")
    if len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
        meta_lines.append(f"- **Saved:** {_short_date(item.saved_at[:10], with_year=True)}")
    if item.topics:
        meta_lines.append(f"- **Topics:** {', '.join(item.topics)}")
    if meta_lines:
        body.append("\n".join(meta_lines))

    return "\n\n".join(body) + "\n"


def format_obsidian_brief(brief: Brief, tz: ZoneInfo, brief_url: str = "") -> str:
    """Render a Brief as an Obsidian vault reference note with deterministic YAML frontmatter."""
    day = date.fromisoformat(brief.date)
    short_date = f"{day.day} {day.strftime('%b %Y')}"
    heading_date = f"{day.strftime('%a')} {short_date}"

    raw_topics: list[str] = []
    for s in brief.stories:
        raw_topics.extend(s.topics)

    sources: list[str] = []
    for item in [*brief.stories, *brief.lines, *brief.reads]:
        if item.source and item.source not in sources:
            sources.append(item.source)

    fm = [
        "---",
        f"title: {_yaml_scalar(f'Morning Brief — {short_date}')}",
        "type: reference",
        "status: active",
        f"topic: {_yaml_topic_list(raw_topics)}",
        f"date: {brief.date}",
        "source: news-brief",
        f"writer: {_yaml_scalar(brief.writer or 'no model')}",
        f"stories: {len(brief.stories)}",
    ]
    if sources:
        fm.append("outlets: [" + ", ".join(_yaml_scalar(src) for src in sources) + "]")
    if brief_url:
        base = brief_url.rstrip("/")
        fm.append(f"url: {_yaml_scalar(f'{base}/{brief.date}')}")
    fm.append("---")

    out = [
        "\n".join(fm),
        f"# Morning Brief — {heading_date}",
        f"*Written by {brief.writer}.*" if brief.writer else "*The outlets’ own headlines (no model).*",
    ]

    if not brief.stories:
        out.append("Nothing new since the last brief.")
    else:
        story_blocks = ["## Stories"]
        for i, s in enumerate(brief.stories, 1):
            link = _safe_md_url(s.url)
            title_md = f"[{_md_escape(s.headline)}]({link})" if link else _md_escape(s.headline)
            lines = [f"### {i}. {title_md} — {s.label}"]
            meta_parts: list[str] = []
            if s.weight:
                meta_parts.append(f"Weight {s.weight}/5")
            if s.place:
                meta_parts.append(s.place)
            if s.topics:
                meta_parts.append(", ".join(s.topics))
            if s.published:
                meta_parts.append(_when_local(s.published, tz))
            if meta_parts:
                lines.append(f"*{' · '.join(meta_parts)}*")
            if s.summary:
                lines.append("")
                lines.append(s.summary)
            safe_also = [(a.label, _safe_md_url(a.url)) for a in s.also if _safe_md_url(a.url)]
            if safe_also:
                also_links = ", ".join(f"[{_md_escape(lbl)}]({u})" for lbl, u in safe_also)
                lines.append("")
                lines.append(f"*Also reported by* {also_links}")
            story_blocks.append("\n".join(lines))
        out.append("\n\n".join(story_blocks))

    if brief.lines:
        items_md: list[str] = []
        for x in brief.lines:
            link = _safe_md_url(x.url)
            src_md = f"[{_md_escape(x.label)}]({link})" if link else _md_escape(x.label)
            items_md.append(f"- {x.text} ({src_md})")
        out.append("## Also\n\n" + "\n".join(items_md))

    if brief.reads:
        heading = "## For the weekend" if day.weekday() >= 5 else "## For later"
        reads_md: list[str] = []
        for r in brief.reads:
            link = _safe_md_url(r.url)
            title_md = f"**[{_md_escape(r.headline)}]({link})**" if link else f"**{_md_escape(r.headline)}**"
            reads_md.append(f"- {title_md} ({r.label})" + (f" — {r.note}" if r.note else ""))
        out.append(heading + "\n\n" + "\n".join(reads_md))

    if brief.failures:
        notes = "\n".join(f"> - {f}" for f in brief.failures)
        out.append("> [!warning] Run notes\n" + notes)

    return "\n\n".join(out) + "\n"


def format_obsidian_reading_list(items: list[SavedItem]) -> str:
    """Render the saved reading list as one deterministic Obsidian reference note."""
    ordered = _sort_items(items)
    active = [i for i in ordered if not i.archived]
    archived = [i for i in ordered if i.archived]

    raw_topics: list[str] = []
    for item in (active or ordered):
        raw_topics.extend(item.topics)

    dates: list[str] = []
    for item in ordered:
        if len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
            dates.append(item.saved_at[:10])
        elif item.brief_date and _DATE.match(item.brief_date):
            dates.append(item.brief_date)
    latest_date = max(dates) if dates else ""

    fm = [
        "---",
        'title: "Saved Reading List"',
        "type: reference",
        "status: active",
        f"topic: {_yaml_topic_list(raw_topics)}",
    ]
    if latest_date:
        fm.append(f"date: {latest_date}")
    fm.extend([
        "source: news-brief",
        f"active: {len(active)}",
        f"archived: {len(archived)}",
        "---",
    ])

    def _entry_md(item: SavedItem) -> str:
        link = _safe_md_url(item.url)
        title_md = f"**[{_md_escape(item.headline)}]({link})**" if link else f"**{_md_escape(item.headline)}**"
        meta: list[str] = []
        if item.label:
            meta.append(item.label)
        if item.brief_date:
            meta.append(_short_date(item.brief_date))
        elif len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
            meta.append(_short_date(item.saved_at[:10]))
        suffix = f" ({' · '.join(meta)})" if meta else ""
        lines = [f"- {title_md}{suffix}"]
        if item.summary:
            lines.append(f"  {item.summary}")
        if item.topics:
            lines.append(f"  *Topics: {', '.join(item.topics)}*")
        return "\n".join(lines)

    out = ["\n".join(fm), "# Saved Reading List"]
    if not ordered:
        out.append("No saved items.")
        return "\n\n".join(out) + "\n"

    if active:
        out.append("## Active\n\n" + "\n\n".join(_entry_md(i) for i in active))
    else:
        out.append("## Active\n\nNo active items.")

    if archived:
        out.append("## Archived\n\n" + "\n\n".join(_entry_md(i) for i in archived))

    return "\n\n".join(out) + "\n"


def _write_if_changed(path: Path, content: str) -> bool:
    """Write `content` atomically only when absent or changed. Returns True if written."""
    try:
        if path.exists() and path.read_text(encoding="utf-8") == content:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    _write(path, content)
    return True


def export_obsidian(
    out_dir: Path,
    store: Store,
    saved_store: SavedStore,
    tz: ZoneInfo,
    brief_url: str = "",
    *,
    day: str | None = None,
    saved_only: bool = False,
) -> tuple[list[Path], list[Path]]:
    """Export Obsidian Markdown notes idempotently into `out_dir`.

    Returns (written_paths, unchanged_paths). Raises FileNotFoundError if a requested brief is missing.
    """
    target_dir = Path(out_dir)
    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"output path is not a directory: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    unchanged: list[Path] = []

    def _emit(filename: str, content: str) -> None:
        dest = target_dir / filename
        if _write_if_changed(dest, content):
            written.append(dest)
        else:
            unchanged.append(dest)

    if saved_only:
        _emit("saved-reading-list.md", format_obsidian_reading_list(saved_store.list()))
        return written, unchanged

    if day:
        brief = store.load(day)
        if brief is None:
            raise FileNotFoundError(f"No brief for {day}.")
        _emit(f"{brief.date}-morning-brief.md", format_obsidian_brief(brief, tz, brief_url))
        return written, unchanged

    brief = store.latest()
    items = saved_store.list()
    if brief is None and not items:
        raise FileNotFoundError("No brief or saved items to export.")
    if brief is not None:
        _emit(f"{brief.date}-morning-brief.md", format_obsidian_brief(brief, tz, brief_url))
    if items:
        _emit("saved-reading-list.md", format_obsidian_reading_list(items))
    return written, unchanged


# --- Broadsheet /saved HTML page ---


_SAVED_CSS = """
<style>
.saved-bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px 16px;
  border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); padding-block: 10px;
  margin-bottom: calc(var(--section) * 0.65); }
.saved-bar .jump { font-size: var(--s-meta); font-style: italic; color: var(--muted); }
.saved-section { margin-top: calc(var(--section) * 0.72); }
.saved-section:first-of-type { margin-top: 0; }
.saved-section h2 { font-family: var(--font-display); font-style: italic; font-weight: 400; font-size: 19px;
  color: var(--muted); margin: 0 0 12px; }
.saved-section .idx { margin-top: 0; }
.saved-archived .item h3, .saved-archived .item p { opacity: 0.72; }
.saved-actions { display: inline-flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; margin-left: auto; }
.act-btn { font: 500 var(--theme-size)/1 var(--font-body); letter-spacing: 0.1em; font-variant-caps: all-small-caps;
  color: var(--ink-2); background: none; border: 1px solid var(--line); border-radius: 2px;
  padding: 5px 10px; min-height: 28px; cursor: pointer; }
.act-btn:hover { color: var(--ink); border-color: var(--ink); }
.act-btn.danger:hover { color: var(--accent); border-color: var(--accent); }
.act-btn[data-copied="true"] { color: var(--accent); border-color: var(--accent); background: var(--surface); }
.saved-kind { font-style: italic; font-size: 13px; color: var(--muted); }
.saved-status { font-style: italic; font-size: var(--s-meta); color: var(--muted); margin: 0 0 16px; min-height: 1.4em; }
@media (max-width: 560px), (pointer: coarse) {
  .act-btn { min-height: 40px; padding: 8px 12px; }
  .saved-actions { margin-left: 0; }
}
@media print {
  .saved-bar, .saved-actions, .saved-status { display: none !important; }
}
</style>
"""

SAVED_PAGE_JS = """
<script>
(() => {
  const main = document.querySelector("[data-saved-page]");
  if (!main) return;
  const statusEl = main.querySelector("[data-saved-status]");
  const say = msg => { if (statusEl) statusEl.textContent = msg; };
  const copyText = async text => {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  };
  const flash = (btn, label) => {
    const prev = btn.dataset.origLabel || btn.textContent;
    btn.dataset.origLabel = prev;
    btn.textContent = label;
    btn.dataset.copied = "true";
    window.setTimeout(() => {
      btn.textContent = prev;
      delete btn.dataset.copied;
    }, 1800);
  };
  main.addEventListener("click", async ev => {
    const copyBtn = ev.target.closest("[data-copy-md], [data-copy-all-md]");
    if (copyBtn) {
      const md = copyBtn.dataset.md || "";
      if (!md) return;
      try {
        await copyText(md);
        flash(copyBtn, "Copied");
        say("Copied Obsidian Markdown to clipboard.");
      } catch (e) {
        say("Could not access clipboard.");
      }
      return;
    }
    const archBtn = ev.target.closest("[data-archive-toggle]");
    if (archBtn) {
      const id = archBtn.dataset.savedId || "";
      const nextArchived = archBtn.dataset.nextArchived === "true";
      if (!id) return;
      archBtn.disabled = true;
      try {
        const res = await fetch("/api/saved/archive", {
          method: "POST",
          credentials: "same-origin",
          headers: {"Content-Type": "application/json", "Accept": "application/json"},
          body: JSON.stringify({id, archived: nextArchived}),
        });
        if (!res.ok) throw new Error("request failed");
        location.reload();
      } catch (e) {
        archBtn.disabled = false;
        say("Could not update item just now.");
      }
      return;
    }
    const rmBtn = ev.target.closest("[data-remove-saved]");
    if (rmBtn) {
      const id = rmBtn.dataset.savedId || "";
      if (!id) return;
      rmBtn.disabled = true;
      try {
        const res = await fetch("/api/saved/" + encodeURIComponent(id), {
          method: "DELETE",
          credentials: "same-origin",
          headers: {"Accept": "application/json"},
        });
        if (!res.ok && res.status !== 404) throw new Error("request failed");
        location.reload();
      } catch (e) {
        rmBtn.disabled = false;
        say("Could not remove item just now.");
      }
    }
  });
})();
</script>
"""


def _attr_md(md: str) -> str:
    """Escape Markdown for safe embedding in an HTML data-* attribute, preserving newlines."""
    from . import render

    return render.e(md).replace("\r\n", "&#10;").replace("\n", "&#10;")


def saved_page(items: list[SavedItem], tweaks: bool = False) -> str:
    """Render the calm broadsheet /saved reading list page."""
    from . import render

    e = render.e
    ordered = _sort_items(items)
    active = [i for i in ordered if not i.archived]
    archived = [i for i in ordered if i.archived]

    by_parts: list[str] = []
    if active:
        by_parts.append(f"{len(active)} active")
    if archived:
        by_parts.append(f"{len(archived)} archived")
    by_line = " · ".join(by_parts) if by_parts else "Nothing saved yet"

    def _render_row(item: SavedItem) -> str:
        display_date = item.brief_date or (item.saved_at[:10] if len(item.saved_at) >= 10 else "")
        date_label = _short_date(display_date) if display_date else "Saved"
        date_html = f'<a href="/{e(item.brief_date)}">{e(date_label)}</a>' if item.brief_date else f"<span>{e(date_label)}</span>"
        kind_label = {"story": "Story", "read": "For later", "line": "Also"}.get(item.kind, "")
        kind_html = f'<span class="saved-kind">{e(kind_label)}</span>' if kind_label else ""

        safe_href = render.safe_url(item.url)
        headline_html = (
            f'<a href="{e(safe_href)}" target="_blank" rel="noopener">{e(item.headline)}</a>'
            if safe_href
            else e(item.headline)
        )
        access = feeds.UNLOCKED if item.via else ("free" if item.source else "")
        badge = render.src(item.label, access) if item.label else ""
        summary_html = f"<p>{e(item.summary)}</p>" if item.summary else ""

        rel_parts: list[str] = []
        if item.topics:
            topic_spans: list[str] = []
            for t in item.topics:
                slug = slugify(t)
                if slug:
                    topic_spans.append(f'<a class="topic" href="/topic/{e(slug)}">{e(t)}</a>')
                else:
                    topic_spans.append(f"<span>{e(t)}</span>")
            rel_parts.append('<span class="topics">' + '<span class="sep" aria-hidden="true">·</span>'.join(topic_spans) + "</span>")
        if item.brief_date:
            rel_parts.append(f'<span class="see"><a href="/{e(item.brief_date)}">In brief · {e(_short_date(item.brief_date, with_year=True))}</a></span>')
        if len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
            rel_parts.append(f'<span class="when">Saved {e(_short_date(item.saved_at[:10]))}</span>')

        item_md = format_item_markdown(item)
        next_arch = "false" if item.archived else "true"
        arch_label = "Restore" if item.archived else "Archive"
        actions = (
            '<span class="saved-actions">'
            f'<button type="button" class="act-btn" data-copy-md data-md="{_attr_md(item_md)}">Copy as Markdown</button>'
            f'<button type="button" class="act-btn" data-archive-toggle data-saved-id="{e(item.id)}" data-next-archived="{next_arch}">{arch_label}</button>'
            f'<button type="button" class="act-btn danger" data-remove-saved data-saved-id="{e(item.id)}">Remove</button>'
            "</span>"
        )
        rel_parts.append(actions)
        return (
            f'<article class="item" data-saved-id="{e(item.id)}">'
            f'<div class="no">{date_html}{kind_html}</div>'
            f"<div><h3>{headline_html}{badge}</h3>{summary_html}"
            f'<div class="rel">{"".join(rel_parts)}</div></div></article>'
        )

    toolbar = ""
    if ordered:
        jumps: list[str] = []
        if active:
            jumps.append(f'<a href="#active">Active ({len(active)})</a>')
        if archived:
            jumps.append(f'<a href="#archived">Archived ({len(archived)})</a>')
        jump_html = '<nav class="jump" aria-label="Reading list sections">' + '<span class="sep" aria-hidden="true">·</span>'.join(jumps) + "</nav>" if jumps else "<span></span>"
        list_md = format_obsidian_reading_list(ordered)
        toolbar = (
            f'<div class="saved-bar">{jump_html}'
            f'<button type="button" class="act-btn" data-copy-all-md data-md="{_attr_md(list_md)}">Copy reading list as Markdown</button>'
            "</div>"
        )

    sections: list[str] = []
    if active:
        rows = "".join(_render_row(i) for i in active)
        sections.append(f'<section class="saved-section" id="active"><h2>Active</h2><div class="idx">{rows}</div></section>')
    elif archived:
        sections.append('<section class="saved-section" id="active"><h2>Active</h2><p class="empty">No active items — everything is archived.</p></section>')
    else:
        sections.append('<p class="empty">Nothing saved yet. Use Save beside any story or read in a brief to keep it here.</p>')

    if archived:
        rows = "".join(_render_row(i) for i in archived)
        sections.append(f'<section class="saved-section saved-archived" id="archived"><h2>Archived</h2><div class="idx">{rows}</div></section>')

    body = (
        f"{_SAVED_CSS}"
        '<main class="sheet" id="content" data-saved-page>'
        f'<header class="plate"><div class="k">Reading list</div><h1 class="n">Saved</h1><div class="by">{e(by_line)}</div></header>'
        f"{toolbar}"
        '<p class="saved-status" data-saved-status role="status" aria-live="polite"></p>'
        f'{"".join(sections)}'
        '<footer class="foot"><nav aria-label="Brief navigation">'
        '<a href="/">Latest brief</a><a href="/archive">All briefs</a>'
        '<a href="/search">Search</a><a href="/topics">Topics</a>'
        "</nav></footer></main>"
        f"{SAVED_PAGE_JS}"
    )
    return render._page("Saved · Morning Brief", body, tweaks)


# --- HTTP API security & dispatch helpers ---


def check_csrf(headers: Any, brief_url: str = "") -> str | None:
    """Validate Origin / Referer / Sec-Fetch-Site for mutating requests.

    Returns an error message string if rejected, or None if allowed.
    """
    sec_fetch = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch and sec_fetch not in {"same-origin", "none"}:
        return "cross-site request rejected"

    host_header = (headers.get("Host") or "").strip()
    allowed_authorities: set[str] = set()
    if host_header:
        for scheme in ("http", "https"):
            auth = _normalize_authority(host_header, scheme)
            if auth:
                allowed_authorities.add(auth)

    brief_origin: tuple[str, str] | None = None
    if brief_url:
        bp = urlsplit(brief_url)
        bscheme = bp.scheme.lower()
        bauth = _normalize_authority(bp.netloc, bscheme) if bp.netloc and bscheme in {"http", "https"} else ""
        if bauth:
            brief_origin = (bscheme, bauth)

    def _origin_matches(raw_url: str) -> bool:
        try:
            parts = urlsplit(raw_url)
        except ValueError:
            return False
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"} or not parts.netloc:
            return False
        auth = _normalize_authority(parts.netloc, scheme)
        if not auth:
            return False
        if auth in allowed_authorities:
            return True
        if brief_origin is not None and (scheme, auth) == brief_origin:
            return True
        return False

    origin = (headers.get("Origin") or "").strip()
    if origin:
        if origin.lower() == "null" or not _origin_matches(origin):
            return "origin mismatch"
        return None

    referer = (headers.get("Referer") or "").strip()
    if referer and not _origin_matches(referer):
        return "referer mismatch"
    return None


def _read_json_body(rfile: Any, headers: Any, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, Any]:
    ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise PermissionError("Content-Type must be application/json")
    raw_len = headers.get("Content-Length")
    if raw_len is None:
        raise ValidationError("Content-Length header is required")
    try:
        length = int(raw_len.strip())
    except ValueError as exc:
        raise ValidationError("invalid Content-Length header") from exc
    if length < 0:
        raise ValidationError("invalid Content-Length header")
    if length > max_bytes:
        raise PayloadTooLargeError(f"request body exceeds {max_bytes} bytes")
    raw = rfile.read(length) if length > 0 else b""
    if len(raw) > max_bytes:
        raise PayloadTooLargeError(f"request body exceeds {max_bytes} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("request body must be valid JSON") from exc
    if not isinstance(data, dict):
        raise ValidationError("request body must be a JSON object")
    return data


def _json_response(status: int, payload: dict[str, Any], close_conn: bool = False) -> tuple[int, str, str, str, bool]:
    return status, json.dumps(payload, ensure_ascii=False), "application/json", "no-store", close_conn


def dispatch_get(
    path: str,
    query: str,
    saved_store: SavedStore,
    tweaks: bool,
) -> tuple[int, str, str, str] | None:
    """Handle GET /saved and GET /api/saved. Returns (status, body, ctype, cache) or None."""
    if path == "/saved":
        return HTTPStatus.OK, saved_page(saved_store.list(), tweaks=tweaks), "text/html; charset=utf-8", "no-store"

    if path == "/api/saved":
        qs = parse_qs(query, keep_blank_values=False)
        status_filter = (qs.get("status") or ["all"])[0].strip().lower()
        if status_filter not in {"all", "active", "archived"}:
            return HTTPStatus.BAD_REQUEST, json.dumps({"error": "status must be all, active, or archived"}), "application/json", "no-store"
        all_items = saved_store.list()
        active_count = sum(1 for i in all_items if not i.archived)
        archived_count = len(all_items) - active_count
        if status_filter == "active":
            shown = [i for i in all_items if not i.archived]
        elif status_filter == "archived":
            shown = [i for i in all_items if i.archived]
        else:
            shown = all_items
        payload = {
            "items": [i.to_dict() for i in shown],
            "counts": {"active": active_count, "archived": archived_count, "total": len(all_items)},
        }
        return HTTPStatus.OK, json.dumps(payload, ensure_ascii=False), "application/json", "no-store"

    return None


def dispatch_mutation(
    method: str,
    path: str,
    headers: Any,
    rfile: Any,
    cfg: Config,
    saved_store: SavedStore,
) -> tuple[int, str, str, str, bool] | None:
    """Handle POST/PATCH/DELETE on /api/saved*. Returns (status, body, ctype, cache, close_conn) or None."""
    if path != "/api/saved" and not path.startswith("/api/saved/"):
        return None

    csrf_err = check_csrf(headers, cfg.brief_url)
    if csrf_err is not None:
        return _json_response(HTTPStatus.FORBIDDEN, {"error": csrf_err}, close_conn=True)

    try:
        if method == "POST" and path == "/api/saved":
            data = _read_json_body(rfile, headers)
            item, created = saved_store.add(data)
            code = HTTPStatus.CREATED if created else HTTPStatus.OK
            return _json_response(code, {"ok": True, "created": created, "item": item.to_dict()})

        if method == "POST" and path == "/api/saved/archive":
            data = _read_json_body(rfile, headers)
            key = data.get("id") or data.get("url") or ""
            if not isinstance(key, str) or not key.strip():
                raise ValidationError("id or url is required")
            archived = data.get("archived", True)
            updated = saved_store.set_archived(key, archived)
            if updated is None:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            return _json_response(HTTPStatus.OK, {"ok": True, "item": updated.to_dict()})

        if method == "POST" and path == "/api/saved/remove":
            data = _read_json_body(rfile, headers)
            key = data.get("id") or data.get("url") or ""
            if not isinstance(key, str) or not key.strip():
                raise ValidationError("id or url is required")
            removed = saved_store.remove(key)
            if removed is None:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            return _json_response(HTTPStatus.OK, {"ok": True, "id": removed.id})

        if method == "DELETE" and path.startswith("/api/saved/"):
            raw_id = unquote(path[len("/api/saved/") :])
            if not raw_id or "/" in raw_id:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            removed = saved_store.remove(raw_id)
            if removed is None:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            return _json_response(HTTPStatus.OK, {"ok": True, "id": removed.id})

        if method == "PATCH" and path.startswith("/api/saved/"):
            raw_id = unquote(path[len("/api/saved/") :])
            if not raw_id or "/" in raw_id:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            data = _read_json_body(rfile, headers)
            if "archived" not in data:
                raise ValidationError("archived field is required")
            updated = saved_store.set_archived(raw_id, data["archived"])
            if updated is None:
                return _json_response(HTTPStatus.NOT_FOUND, {"error": "saved item not found"})
            return _json_response(HTTPStatus.OK, {"ok": True, "item": updated.to_dict()})

        return _json_response(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})
    except PayloadTooLargeError as exc:
        return _json_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)}, close_conn=True)
    except PermissionError as exc:
        return _json_response(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": str(exc)}, close_conn=True)
    except ValidationError as exc:
        return _json_response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


# --- CLI integration (`python -m brief saved` & `export --obsidian`) ---


def register_cli(subparsers: argparse._SubParsersAction) -> None:
    """Register the `saved` CLI subcommand on the main argument parser."""
    p = subparsers.add_parser("saved", help="manage the synced reading list (list, add, archive, unarchive, remove)")
    p.add_argument("--all", action="store_true", help="include archived items when listing")
    p.add_argument("--archived", action="store_true", help="show only archived items when listing")
    p.add_argument("--json", action="store_true", help="print output as JSON")

    act = p.add_subparsers(dest="saved_cmd")

    ls = act.add_parser("list", help="list saved items")
    ls.add_argument("--all", action="store_true", help="include archived items")
    ls.add_argument("--archived", action="store_true", help="show only archived items")
    ls.add_argument("--json", action="store_true", help="print output as JSON")

    add = act.add_parser("add", help="save an article URL to the reading list")
    add.add_argument("url", help="article http(s) URL")
    add.add_argument("--headline", required=True, help="article headline")
    add.add_argument("--summary", default="", help="short summary or note")
    add.add_argument("--source", default="", help="outlet name (e.g. BBC, FT)")
    add.add_argument("--via", default="", help="access channel (e.g. FT Edit)")
    add.add_argument("--date", dest="brief_date", default="", metavar="YYYY-MM-DD", help="brief date")
    add.add_argument("--kind", default="story", choices=sorted(VALID_KINDS), help="item kind")
    add.add_argument("--topic", dest="topics", action="append", default=[], help="topic tag (repeatable)")
    add.add_argument("--id", default="", help="optional explicit URL-safe ID")
    add.add_argument("--json", action="store_true", help="print output as JSON")

    for name, help_text in (
        ("archive", "archive a saved item by ID or URL"),
        ("unarchive", "restore an archived item by ID or URL"),
        ("remove", "remove a saved item by ID or URL"),
    ):
        sp = act.add_parser(name, help=help_text)
        sp.add_argument("id", help="saved item ID or URL")
        sp.add_argument("--json", action="store_true", help="print output as JSON")


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def cli_saved(cfg: Config, args: argparse.Namespace) -> int:
    saved_store = SavedStore(cfg.data_dir)
    cmd = getattr(args, "saved_cmd", None) or "list"
    as_json = bool(getattr(args, "json", False))

    try:
        if cmd == "list":
            if getattr(args, "archived", False):
                status = "archived"
            elif getattr(args, "all", False):
                status = "all"
            else:
                status = "active"
            all_items = saved_store.list()
            shown = saved_store.list(status=status)
            if as_json:
                active_n = sum(1 for i in all_items if not i.archived)
                _print_json({
                    "items": [i.to_dict() for i in shown],
                    "counts": {"active": active_n, "archived": len(all_items) - active_n, "total": len(all_items)},
                })
                return 0
            if not shown:
                print("No saved items.")
                return 0
            for item in shown:
                flag = "[archived] " if item.archived else ""
                meta = " · ".join(x for x in (item.label, _short_date(item.brief_date) if item.brief_date else "") if x)
                suffix = f" ({meta})" if meta else ""
                print(f"{item.id}  {flag}{item.headline}{suffix}\n  {item.url}")
            return 0

        if cmd == "add":
            payload: dict[str, Any] = {
                "url": args.url,
                "headline": args.headline,
                "summary": args.summary,
                "source": args.source,
                "via": args.via,
                "brief_date": args.brief_date,
                "kind": args.kind,
                "topics": list(args.topics or []),
            }
            if args.id:
                payload["id"] = args.id
            item, created = saved_store.add(payload)
            if as_json:
                _print_json({"ok": True, "created": created, "item": item.to_dict()})
            else:
                verb = "Saved" if created else "Updated"
                print(f"{verb} {item.id}: {item.headline}")
            return 0

        if cmd in {"archive", "unarchive"}:
            archived = cmd == "archive"
            updated = saved_store.set_archived(args.id, archived=archived)
            if updated is None:
                msg = f"Saved item not found: {args.id}"
                if as_json:
                    _print_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            if as_json:
                _print_json({"ok": True, "item": updated.to_dict()})
            else:
                verb = "Archived" if archived else "Restored"
                print(f"{verb} {updated.id}: {updated.headline}")
            return 0

        if cmd == "remove":
            removed = saved_store.remove(args.id)
            if removed is None:
                msg = f"Saved item not found: {args.id}"
                if as_json:
                    _print_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            if as_json:
                _print_json({"ok": True, "id": removed.id})
            else:
                print(f"Removed {removed.id}: {removed.headline}")
            return 0
    except ValidationError as exc:
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"Invalid input: {exc}", file=sys.stderr)
        return 1

    return 1


def cli_export_obsidian(cfg: Config, store: Store, args: argparse.Namespace) -> int:
    saved_store = SavedStore(cfg.data_dir)
    if args.saved_only and args.date:
        print("--saved-only and --date cannot be used together.", file=sys.stderr)
        return 1
    try:
        written, unchanged = export_obsidian(
            Path(args.obsidian),
            store,
            saved_store,
            cfg.tz,
            cfg.brief_url,
            day=args.date,
            saved_only=args.saved_only,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for p in written:
        print(f"written {p}")
    for p in unchanged:
        print(f"unchanged {p}")
    return 0
