"""Canonical Obsidian-friendly Markdown exporter for briefs and saved reading lists."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Sequence
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import feeds, render
from .index import slugify
from .model import Brief
from .store import _DATE

if TYPE_CHECKING:
    from .saved import SavedItem

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_YAML_BARE_SLUG = re.compile(r"^[a-z0-9-]+$")
_MD_DEST_UNSAFE = re.compile(r"[\s()\\]")


def obsidian_slug(text: str) -> str:
    """Normalise text into a deterministic ASCII lowercase-kebab-case slug via NFKD folding."""
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def _clean_inline(value: object) -> str:
    """Strip control characters and collapse newlines/whitespace for inline Markdown and YAML text."""
    return " ".join(_CTRL_RE.sub(" ", str(value or "")).split())


def _yaml_scalar(value: object) -> str:
    return json.dumps(_clean_inline(value), ensure_ascii=False)


def _yaml_date(raw: object) -> str:
    cleaned = _clean_inline(raw)
    return cleaned if _DATE.match(cleaned) else _yaml_scalar(cleaned)


def _topic_slugs(topics: Sequence[str]) -> list[str]:
    slugs: list[str] = []
    for raw in topics:
        slug = obsidian_slug(raw) or slugify(raw)
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs


def _yaml_topic_list(topics: Sequence[str]) -> str:
    slugs = _topic_slugs(topics)
    if not slugs:
        return "[]"
    rendered = [s if _YAML_BARE_SLUG.match(s) else _yaml_scalar(s) for s in slugs]
    return "[" + ", ".join(rendered) + "]"


def _md_escape(text: object) -> str:
    return _clean_inline(text).replace("[", "\\[").replace("]", "\\]")


def _encode_dest_char(match: re.Match[str]) -> str:
    ch = match.group(0)
    if ch == "(":
        return "%28"
    if ch == ")":
        return "%29"
    if ch == "\\":
        return "%5C"
    return quote(ch, safe="")


def safe_md_url(url: object) -> str:
    """Validate an http(s) URL via render.safe_url() and encode characters that break Markdown links."""
    try:
        href = render.safe_url(url)
    except ValueError:
        return ""
    if not href:
        return ""
    return _MD_DEST_UNSAFE.sub(_encode_dest_char, href)


def _short_date(day_str: str, with_year: bool = False) -> str:
    try:
        d = date.fromisoformat(day_str)
        return f"{d.day} {d.strftime('%b %Y')}" if with_year else f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return _clean_inline(day_str)


def _when_local(published: str, tz: ZoneInfo) -> str:
    try:
        return datetime.fromisoformat(published).astimezone(tz).strftime("%a %H:%M")
    except ValueError:
        return _clean_inline(published)


def _sort_saved(items: Sequence[SavedItem]) -> list[SavedItem]:
    return sorted(items, key=lambda x: (x.saved_at, x.id), reverse=True)


def format_brief_markdown(brief: Brief, tz: ZoneInfo, brief_url: str = "") -> str:
    """Render a Brief as canonical Obsidian-friendly Markdown with deterministic YAML frontmatter."""
    try:
        day: date | None = date.fromisoformat(brief.date)
    except ValueError:
        day = None
    if day is not None:
        short_date = f"{day.day} {day.strftime('%b %Y')}"
        heading_date = f"{day.strftime('%a')} {short_date}"
    else:
        short_date = _clean_inline(brief.date)
        heading_date = short_date

    raw_topics: list[str] = []
    for s in brief.stories:
        raw_topics.extend(s.topics)
    topic_slugs = _topic_slugs(raw_topics)

    sources: list[str] = []
    for item in [*brief.stories, *brief.lines, *brief.reads]:
        src_clean = _clean_inline(item.source)
        if src_clean and src_clean not in sources:
            sources.append(src_clean)

    writer_clean = _clean_inline(brief.writer)
    fm = [
        "---",
        f"title: {_yaml_scalar(f'Morning Brief — {short_date}')}",
        "type: reference",
        "status: active",
        f"topic: {_yaml_topic_list(raw_topics)}",
        f"date: {_yaml_date(brief.date)}",
        f"issued: {_yaml_scalar(brief.issued)}",
        f"writer: {_yaml_scalar(writer_clean or 'no model')}",
        "outlets: [" + ", ".join(_yaml_scalar(src) for src in sources) + "]",
        f"stories: {len(brief.stories)}",
        f"lines: {len(brief.lines)}",
        f"reads: {len(brief.reads)}",
        f"candidates: {brief.candidates}",
        "source: news-brief",
    ]
    tags = ["news-brief", *(slug for slug in topic_slugs if slug != "news-brief")]
    fm.append("tags:")
    fm.extend(f"  - {tag if _YAML_BARE_SLUG.match(tag) else _yaml_scalar(tag)}" for tag in tags)

    cleaned_base = brief_url.strip().rstrip("/") if brief_url else ""
    safe_base = safe_md_url(cleaned_base) if cleaned_base else ""
    if safe_base:
        fm.append(f"url: {_yaml_scalar(f'{safe_base}/{_clean_inline(brief.date)}')}")
    fm.append("---")

    out = [
        "\n".join(fm),
        f"# Morning Brief — {heading_date}",
        f"*Written by {writer_clean}.*" if writer_clean else "*The outlets’ own headlines (no model).*",
    ]

    if not brief.stories:
        out.append("Nothing new since the last brief.")
    else:
        story_blocks = ["## Stories"]
        for i, s in enumerate(brief.stories, 1):
            link = safe_md_url(s.url)
            title_md = f"[{_md_escape(s.headline)}]({link})" if link else _md_escape(s.headline)
            label_clean = _clean_inline(s.label)
            lines = [f"### {i}. {title_md} — {label_clean}" if label_clean else f"### {i}. {title_md}"]
            meta_parts: list[str] = []
            if s.weight:
                meta_parts.append(f"Weight {s.weight}/5")
            place_clean = _clean_inline(s.place)
            if place_clean:
                meta_parts.append(place_clean)
            cleaned_topics = [_clean_inline(t) for t in s.topics if _clean_inline(t)]
            if cleaned_topics:
                meta_parts.append(", ".join(cleaned_topics))
            if s.published:
                meta_parts.append(_when_local(s.published, tz))
            if meta_parts:
                lines.append(f"*{' · '.join(meta_parts)}*")
            summary_clean = _clean_inline(s.summary)
            if summary_clean:
                lines.append("")
                lines.append(summary_clean)
            safe_also: list[tuple[str, str]] = []
            for a in s.also:
                if a.access == feeds.PAYWALLED:
                    continue
                also_link = safe_md_url(a.url)
                if also_link:
                    safe_also.append((_md_escape(a.label), also_link))
            if safe_also:
                also_links = ", ".join(f"[{lbl}]({u})" for lbl, u in safe_also)
                lines.append("")
                lines.append(f"*Also reported by* {also_links}")
            story_blocks.append("\n".join(lines))
        out.append("\n\n".join(story_blocks))

    if brief.lines:
        items_md: list[str] = []
        for x in brief.lines:
            link = safe_md_url(x.url)
            src_md = f"[{_md_escape(x.label)}]({link})" if link else _md_escape(x.label)
            items_md.append(f"- {_clean_inline(x.text)} ({src_md})")
        out.append("## Also\n\n" + "\n".join(items_md))

    if brief.reads:
        heading = "## For the weekend" if (day is not None and day.weekday() >= 5) else "## For later"
        reads_md: list[str] = []
        for r in brief.reads:
            link = safe_md_url(r.url)
            title_md = f"**[{_md_escape(r.headline)}]({link})**" if link else f"**{_md_escape(r.headline)}**"
            note_clean = _clean_inline(r.note)
            label_clean = _clean_inline(r.label)
            reads_md.append(f"- {title_md} ({label_clean})" + (f" — {note_clean}" if note_clean else ""))
        out.append(heading + "\n\n" + "\n".join(reads_md))

    if brief.failures:
        notes = "\n".join(f"> - {_clean_inline(f)}" for f in brief.failures if _clean_inline(f))
        if notes:
            out.append("> [!warning] Run notes\n" + notes)

    return "\n\n".join(out) + "\n"


format_obsidian_brief = format_brief_markdown


def format_saved_item_markdown(item: SavedItem) -> str:
    """Render one saved bookmark as an Obsidian note with deterministic YAML frontmatter."""
    note_date = item.brief_date or (item.saved_at[:10] if len(item.saved_at) >= 10 else "")
    status = "archived" if item.archived else "active"
    safe_link = safe_md_url(item.url)
    label_clean = _clean_inline(item.label)
    fm = [
        "---",
        f"title: {_yaml_scalar(item.headline)}",
        "type: reference",
        f"status: {status}",
        f"topic: {_yaml_topic_list(item.topics)}",
    ]
    if note_date:
        fm.append(f"date: {_yaml_date(note_date)}")
    fm.append("source: news-brief")
    if label_clean:
        fm.append(f"outlet: {_yaml_scalar(label_clean)}")
    if safe_link:
        fm.append(f"url: {_yaml_scalar(safe_link)}")
    fm.append("---")

    body = ["\n".join(fm), f"# {_md_escape(item.headline)}"]
    summary_clean = _clean_inline(item.summary)
    if summary_clean:
        body.append(summary_clean)

    meta_lines: list[str] = []
    if safe_link:
        link_label = _md_escape(label_clean) if label_clean else safe_link
        meta_lines.append(f"- **Source:** [{link_label}]({safe_link})")
    elif label_clean:
        meta_lines.append(f"- **Source:** {label_clean}")
    if item.brief_date:
        meta_lines.append(f"- **Brief:** {_short_date(item.brief_date, with_year=True)}")
    if len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
        meta_lines.append(f"- **Saved:** {_short_date(item.saved_at[:10], with_year=True)}")
    cleaned_topics = [_clean_inline(t) for t in item.topics if _clean_inline(t)]
    if cleaned_topics:
        meta_lines.append(f"- **Topics:** {', '.join(cleaned_topics)}")
    if meta_lines:
        body.append("\n".join(meta_lines))

    return "\n\n".join(body) + "\n"


def format_saved_list_markdown(items: Sequence[SavedItem]) -> str:
    """Render the saved reading list as one deterministic Obsidian reference note."""
    ordered = _sort_saved(items)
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
        link = safe_md_url(item.url)
        title_md = f"**[{_md_escape(item.headline)}]({link})**" if link else f"**{_md_escape(item.headline)}**"
        meta: list[str] = []
        label_clean = _clean_inline(item.label)
        if label_clean:
            meta.append(label_clean)
        if item.brief_date:
            meta.append(_short_date(item.brief_date))
        elif len(item.saved_at) >= 10 and _DATE.match(item.saved_at[:10]):
            meta.append(_short_date(item.saved_at[:10]))
        suffix = f" ({' · '.join(meta)})" if meta else ""
        lines = [f"- {title_md}{suffix}"]
        summary_clean = _clean_inline(item.summary)
        if summary_clean:
            lines.append(f"  {summary_clean}")
        cleaned_topics = [_clean_inline(t) for t in item.topics if _clean_inline(t)]
        if cleaned_topics:
            lines.append(f"  *Topics: {', '.join(cleaned_topics)}*")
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


def _posix_umask() -> int:
    """Read the process umask on POSIX without mutating it on Linux when /proc is available."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("Umask:"):
                return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    current = os.umask(0o022)
    os.umask(current)
    return current


def atomic_write(dest: Path, content: str, *, readable: bool = False) -> None:
    """Write UTF-8 LF text atomically with fsync, refusing to overwrite an existing symlink.

    When `readable` is True on POSIX, exported notes receive readable permissions (preserving
    existing file mode or using 0o644 masked by umask); internal store files keep 0o600.
    """
    if dest.is_symlink():
        raise OSError(f"Refusing to write through symlink: {dest}")
    target_mode: int | None = None
    if readable and os.name != "nt":
        try:
            target_mode = dest.stat().st_mode & 0o777
        except FileNotFoundError:
            target_mode = 0o644 & ~_posix_umask()
        except OSError:
            target_mode = None
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if target_mode is not None:
            os.chmod(tmp, target_mode)
        if dest.is_symlink():
            raise OSError(f"Refusing to overwrite symlink: {dest}")
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_if_changed(dest: Path, content: str) -> bool:
    """Write `content` atomically only when absent or changed; refuse symlinks. Returns True if written."""
    if dest.is_symlink():
        raise OSError(f"Refusing to write through symlink: {dest}")
    if dest.exists():
        if dest.is_dir():
            raise IsADirectoryError(f"Destination is a directory: {dest}")
        try:
            if dest.read_text(encoding="utf-8") == content:
                return False
        except UnicodeDecodeError:
            pass
    atomic_write(dest, content, readable=True)
    return True
