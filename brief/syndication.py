"""Syndication and JSON APIs: Atom 1.0 (/feed.xml), JSON Feed 1.1 (/feed.json),
single-brief JSON (/api/brief/<YYYY-MM-DD>.json), Homepage widget status (/api/status.json),
and readiness/health payloads."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from . import render
from .index import BriefMeta, slugify
from .model import Brief, digest

ATOM_NS = "http://www.w3.org/2005/Atom"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
ET.register_namespace("", ATOM_NS)

READY_MAX_AGE = timedelta(hours=26)
DEFAULT_FEED_LIMIT = 20

_XML_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _xml_safe(text: object) -> str:
    return _XML_CTRL.sub("", str(text))


def _esc(text: object) -> str:
    return escape(_xml_safe(text), quote=True)


def _html_link(url: object, text: object) -> str:
    href = render.safe_url(url)
    if not href:
        return _esc(text)
    return f'<a href="{_esc(href)}">{_esc(text)}</a>'


def _safe_base(base_url: str) -> str:
    return render.safe_url(base_url).rstrip("/") if base_url else ""


def _short_date(day_str: str) -> str:
    try:
        d = date.fromisoformat(day_str)
        return f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return day_str


def _rfc3339(ts: str, fallback_day: str = "") -> str:
    """Return an RFC 3339 timestamp with timezone offset, falling back safely if malformed/naive."""
    if isinstance(ts, str) and ts.strip():
        try:
            dt = datetime.fromisoformat(ts.strip())
            if dt.tzinfo is not None:
                return dt.isoformat(timespec="seconds")
        except ValueError:
            pass
    if fallback_day:
        try:
            d = date.fromisoformat(fallback_day)
            return f"{d.isoformat()}T00:00:00Z"
        except ValueError:
            pass
    return "1970-01-01T00:00:00Z"


def _entry_title(b: Brief) -> str:
    when = _short_date(b.date)
    if b.stories:
        return f"Morning Brief, {when}: {b.stories[0].headline}"
    return f"Morning Brief, {when}: Nothing new"


def _entry_summary(b: Brief) -> str:
    if not b.stories:
        return "Nothing new since the last brief."
    lead = b.stories[0]
    if len(b.stories) == 1:
        return lead.summary or lead.headline
    more = ", ".join(s.headline for s in b.stories[1:3])
    suffix = f" Also: {more}." if more else ""
    return f"{lead.summary or lead.headline}{suffix}"


def _entry_text(b: Brief) -> str:
    if not b.stories and not b.lines and not b.reads:
        return "Nothing new since the last brief."
    parts: list[str] = []
    for i, s in enumerate(b.stories, 1):
        line = f"{i}. {s.headline} [{s.label}]"
        if s.summary:
            line += f"\n   {s.summary}"
        href = render.safe_url(s.url)
        if href:
            line += f"\n   {href}"
        parts.append(line)
    if b.lines:
        line_rows = []
        for x in b.lines:
            href = render.safe_url(x.url)
            line_rows.append(f"- {x.text} [{x.label}] ({href})" if href else f"- {x.text} [{x.label}]")
        parts.append("Also:\n" + "\n".join(line_rows))
    if b.reads:
        read_rows = []
        for r in b.reads:
            href = render.safe_url(r.url)
            row = f"- {r.headline} [{r.label}]: {r.note}" if r.note else f"- {r.headline} [{r.label}]"
            if href:
                row += f" ({href})"
            read_rows.append(row)
        parts.append("For later:\n" + "\n".join(read_rows))
    return "\n\n".join(parts)


def _entry_html(b: Brief) -> str:
    if not b.stories and not b.lines and not b.reads:
        return "<p>Nothing new since the last brief.</p>"
    parts: list[str] = []
    if b.stories:
        items = []
        for s in b.stories:
            summary = f"<p>{_esc(s.summary)}</p>" if s.summary else ""
            items.append(
                f"<li><p>{_html_link(s.url, s.headline)} <small>({_esc(s.label)})</small></p>{summary}</li>"
            )
        parts.append(f"<ol>{''.join(items)}</ol>")
    if b.lines:
        lis = "".join(
            f"<li>{_html_link(x.url, x.text)} <small>({_esc(x.label)})</small></li>"
            for x in b.lines
        )
        parts.append(f"<h3>Also</h3><ul>{lis}</ul>")
    if b.reads:
        lis = "".join(
            f"<li>{_html_link(r.url, r.headline)} <small>({_esc(r.label)})</small>"
            + (f" — {_esc(r.note)}" if r.note else "")
            + "</li>"
            for r in b.reads
        )
        parts.append(f"<h3>For later</h3><ul>{lis}</ul>")
    return "".join(parts)


def _unique_topics(b: Brief) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for s in b.stories:
        for topic in s.topics:
            slug = slugify(topic)
            if slug and slug not in seen:
                seen.add(slug)
                out.append((slug, topic.strip()))
    return out


def atom_feed(briefs: list[Brief], base_url: str = "") -> bytes:
    """Build a valid Atom 1.0 XML feed from recent briefs (newest first)."""
    base = _safe_base(base_url)
    feed_href = f"{base}/feed.xml" if base else "/feed.xml"
    home_href = f"{base}/" if base else "/"
    feed_id = f"{base}/feed.xml" if base else "urn:news-brief:feed"

    root = ET.Element(f"{{{ATOM_NS}}}feed", {XML_LANG: "en-GB"})
    ET.SubElement(root, f"{{{ATOM_NS}}}id").text = feed_id
    ET.SubElement(root, f"{{{ATOM_NS}}}title").text = "Morning Brief"
    ET.SubElement(root, f"{{{ATOM_NS}}}subtitle").text = "A daily morning brief of world news."
    ET.SubElement(root, f"{{{ATOM_NS}}}link", {"rel": "self", "type": "application/atom+xml", "href": feed_href})
    ET.SubElement(root, f"{{{ATOM_NS}}}link", {"rel": "alternate", "type": "text/html", "href": home_href})
    updated = _rfc3339(briefs[0].issued, briefs[0].date) if briefs else "1970-01-01T00:00:00Z"
    ET.SubElement(root, f"{{{ATOM_NS}}}updated").text = updated
    ET.SubElement(root, f"{{{ATOM_NS}}}generator").text = "news-brief"

    for b in briefs:
        entry = ET.SubElement(root, f"{{{ATOM_NS}}}entry")
        safe_day = _xml_safe(b.date).lstrip("/")
        entry_url = f"{base}/{safe_day}" if base else f"/{safe_day}"
        entry_id = f"{base}/{safe_day}" if base else f"urn:news-brief:brief:{safe_day}"
        ts = _rfc3339(b.issued, b.date)

        ET.SubElement(entry, f"{{{ATOM_NS}}}id").text = entry_id
        ET.SubElement(entry, f"{{{ATOM_NS}}}title").text = _xml_safe(_entry_title(b))
        ET.SubElement(entry, f"{{{ATOM_NS}}}link", {"rel": "alternate", "type": "text/html", "href": entry_url})
        ET.SubElement(entry, f"{{{ATOM_NS}}}published").text = ts
        ET.SubElement(entry, f"{{{ATOM_NS}}}updated").text = ts

        author = ET.SubElement(entry, f"{{{ATOM_NS}}}author")
        ET.SubElement(author, f"{{{ATOM_NS}}}name").text = _xml_safe(b.writer or "Morning Brief")

        summary = ET.SubElement(entry, f"{{{ATOM_NS}}}summary", {"type": "text"})
        summary.text = _xml_safe(_entry_summary(b))

        content = ET.SubElement(entry, f"{{{ATOM_NS}}}content", {"type": "html"})
        content.text = _entry_html(b)

        for slug, label in _unique_topics(b):
            ET.SubElement(entry, f"{{{ATOM_NS}}}category", {"term": _xml_safe(slug), "label": _xml_safe(label)})

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def json_feed(briefs: list[Brief], base_url: str = "") -> str:
    """Build a valid JSON Feed 1.1 document from recent briefs (newest first)."""
    base = _safe_base(base_url)
    items = []
    for b in briefs:
        safe_day = _xml_safe(b.date).lstrip("/")
        entry_url = f"{base}/{safe_day}" if base else f"/{safe_day}"
        entry_id = f"{base}/{safe_day}" if base else f"urn:news-brief:brief:{safe_day}"
        ts = _rfc3339(b.issued, b.date)
        tags = [label for _, label in _unique_topics(b)]
        items.append(
            {
                "id": entry_id,
                "url": entry_url,
                "title": _entry_title(b),
                "summary": _entry_summary(b),
                "content_text": _entry_text(b),
                "content_html": _entry_html(b),
                "date_published": ts,
                "date_modified": ts,
                "authors": [{"name": b.writer or "Morning Brief"}],
                "tags": tags,
                "language": "en-GB",
            }
        )
    doc = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": "Morning Brief",
        "home_page_url": f"{base}/" if base else "/",
        "feed_url": f"{base}/feed.json" if base else "/feed.json",
        "description": "A daily morning brief of world news.",
        "language": "en-GB",
        "icon": f"{base}/icon-192.png" if base else "/icon-192.png",
        "favicon": f"{base}/favicon-32.png" if base else "/favicon-32.png",
        "items": items,
    }
    return json.dumps(doc, ensure_ascii=False)


def brief_json(brief: Brief, base_url: str = "") -> dict:
    """Single-brief JSON payload for /api/brief/<YYYY-MM-DD>.json."""
    return digest(brief, _safe_base(base_url))


def parse_freshness(
    last_success: object,
    tz: ZoneInfo,
    now: datetime | None = None,
    max_age: timedelta = READY_MAX_AGE,
) -> tuple[bool, float | None]:
    """Compute (ready, age_hours) from state['last_success'].

    Malformed, missing, or timezone-naive timestamps safely return (False, None).
    """
    if not isinstance(last_success, str) or not last_success.strip():
        return False, None
    try:
        parsed = datetime.fromisoformat(last_success.strip())
    except ValueError:
        return False, None
    if parsed.tzinfo is None:
        return False, None
    ref = (now or datetime.now(tz)).astimezone(tz)
    delta = ref - parsed.astimezone(tz)
    age_hours = round(delta.total_seconds() / 3600, 2)
    return delta < max_age, age_hours


def pending_age_minutes(pending_path: Path, now: datetime | None = None) -> float | None:
    """Minutes since pending.json was last written, or None if absent."""
    try:
        st = pending_path.stat()
    except OSError:
        return None
    ref_ts = now.timestamp() if now is not None else datetime.now().timestamp()
    return round(max(0.0, (ref_ts - st.st_mtime) / 60), 1)


def healthz_payload(state: dict) -> dict:
    """Lean /healthz response: omits the unlocked_seen UUID list."""
    lean = {k: v for k, v in state.items() if k != "unlocked_seen"}
    return {"ok": True} | lean


def readyz_payload(
    state: dict,
    latest: BriefMeta | None,
    pending_path: Path,
    tz: ZoneInfo,
    now: datetime | None = None,
) -> tuple[bool, dict]:
    """Enriched /readyz status and JSON payload."""
    last = state.get("last_success")
    ready, age_hours = parse_freshness(last, tz, now=now)
    by_model = latest.by_model if latest is not None else False
    degraded = bool(state.get("last_error")) or (latest is not None and not latest.by_model)
    payload = {
        "ready": ready,
        "last_success": last,
        "age_hours": age_hours,
        "latest_date": latest.date if latest is not None else None,
        "by_model": by_model,
        "degraded": degraded,
        "pending_age_minutes": pending_age_minutes(pending_path, now=now),
    }
    return ready, payload


def status_payload(
    state: dict,
    latest: BriefMeta | None,
    tz: ZoneInfo,
    now: datetime | None = None,
) -> dict:
    """Compact Homepage customapi widget summary for /api/status.json."""
    ready, age_hours = parse_freshness(state.get("last_success"), tz, now=now)
    return {
        "date": latest.date if latest is not None else None,
        "lead": latest.lead_headline if latest is not None else "",
        "stories": latest.story_count if latest is not None else 0,
        "candidates": latest.candidates if latest is not None else 0,
        "by_model": latest.by_model if latest is not None else False,
        "age_hours": age_hours,
        "ready": ready,
    }
