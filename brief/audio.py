"""Morning audio briefing: newsreader script compiler, TTS synthesis, atomic audio storage,
HTTP Range helper, and private RSS 2.0 + iTunes podcast feed (/podcast.xml)."""

from __future__ import annotations

import hashlib
import http.client
import inspect
import io
import json
import logging
import os
import re
import struct
import tempfile
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from .config import Config
from .model import Brief, Story
from .store import Store, atomic_write_bytes, atomic_write_text, file_lock

log = logging.getLogger(__name__)

SUPPORTED_FORMATS: dict[str, str] = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
}
_FORMAT_PRIORITY: tuple[str, ...] = ("mp3", "ogg", "wav")

WORDS_PER_MINUTE = 150
DEFAULT_TTS_TIMEOUT = 120.0
MAX_AUDIO_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap on TTS responses
_STREAM_CHUNK_BYTES = 64 * 1024  # 64 KiB streaming chunks
_STALE_TMP_SECONDS = 3600.0  # prune orphaned temp files older than 1 hour
MAX_SCRIPT_CHARS = 4000  # OpenAI-compatible TTS enforces a 4,096-char ceiling
DEFAULT_PODCAST_LIMIT = 30
MAX_MAIN_STORIES = 7
MAX_BODY_WORDS = 620
MAX_WRAP_WORDS = 740

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("itunes", ITUNES_NS)

_DATE_RE = re.compile(r"\A(\d{4}-\d{2}-\d{2})\Z")
_AUDIO_FILENAME_RE = re.compile(r"\A(\d{4}-\d{2}-\d{2})\.(mp3|wav|ogg)\Z")
_XML_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\((?:[^()\s]+|\([^)]*\))*\)")
_URL_RE = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
_MD_CODE_RE = re.compile(r"`([^`]*)`")
_MD_STRIKE_RE = re.compile(r"~~([^~]+)~~")
_MD_EMPH_RE = re.compile(r"(?<!\w)(\*\*|__|[*_])(?=\S)(.+?)(?<=\S)\1(?!\w)")
_MD_PREFIX_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+)")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)|\[\s*\]")

_CURRENCY_MAG_RE = re.compile(
    r"(?<!\w)([$£€])(\d+(?:,\d{3})*(?:\.\d+)?)\s*(tn|tr|bn|mn|m|k)\b(?=\s+([A-Za-z]+))?",
    re.IGNORECASE,
)
_CURRENCY_PLAIN_RE = re.compile(r"(?<!\w)([$£€])(\d+(?:,\d{3})*(?:\.\d+)?)\b")
_CURRENCY_NAMES: dict[str, tuple[str, str]] = {
    "$": ("dollar", "dollars"),
    "£": ("pound", "pounds"),
    "€": ("euro", "euros"),
}
_MAG_NAMES: dict[str, str] = {
    "tn": "trillion",
    "tr": "trillion",
    "bn": "billion",
    "mn": "million",
    "m": "million",
    "k": "thousand",
}
# Words after a currency amount where the currency acts as a noun ("worth $5bn in sales")
# rather than a modifier ("a $7.5bn deal").
_CURRENCY_PLURAL_FOLLOWERS = frozenset({
    "a", "after", "an", "and", "are", "as", "at", "before", "but", "by", "could",
    "each", "for", "from", "had", "has", "have", "in", "into", "is", "last", "less",
    "more", "next", "now", "of", "on", "or", "over", "per", "should", "since", "so",
    "than", "that", "the", "these", "this", "to", "under", "was", "were", "which",
    "while", "will", "with", "would", "yet",
})

_NUM_UNIT_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*tn\b", re.IGNORECASE), lambda m: f"{m.group(1)} trillion"),
    (re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*bn\b", re.IGNORECASE), lambda m: f"{m.group(1)} billion"),
    (re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*mn\b", re.IGNORECASE), lambda m: f"{m.group(1)} million"),
    (
        re.compile(r"\b(\d+(?:\.\d+)?)\s*bps?\b", re.IGNORECASE),
        lambda m: f"{m.group(1)} {'basis point' if m.group(1) == '1' else 'basis points'}",
    ),
    (re.compile(r"\b(\d+(?:\.\d+)?)\s*kph\b", re.IGNORECASE), lambda m: f"{m.group(1)} kilometres per hour"),
    (re.compile(r"\b(\d+(?:\.\d+)?)\s*mph\b", re.IGNORECASE), lambda m: f"{m.group(1)} miles per hour"),
    (
        re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*km\b", re.IGNORECASE),
        lambda m: f"{m.group(1)} {'kilometre' if m.group(1) == '1' else 'kilometres'}",
    ),
    (re.compile(r"(\d+(?:\.\d+)?)\s*%"), lambda m: f"{m.group(1)} per cent"),
)

_ABBREV_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bU\.S\.A\.(?!\w)"), "US"),
    (re.compile(r"\bU\.S\.(?!\w)"), "US"),
    (re.compile(r"\bU\.K\.(?!\w)"), "UK"),
    (re.compile(r"\bE\.U\.(?!\w)"), "EU"),
    (re.compile(r"\bU\.N\.(?!\w)"), "UN"),
    (re.compile(r"\be\.g\.(?!\w)", re.IGNORECASE), "for example"),
    (re.compile(r"\bi\.e\.(?!\w)", re.IGNORECASE), "that is"),
    (re.compile(r"\betc\.(?!\w)", re.IGNORECASE), "and so on"),
    (re.compile(r"\bapprox\.(?!\w)", re.IGNORECASE), "approximately"),
    (re.compile(r"\best\.(?!\w)", re.IGNORECASE), "estimated"),
    (re.compile(r"\bvs\.?(?=\s)", re.IGNORECASE), "versus"),
    (re.compile(r"\bgov'?t\b", re.IGNORECASE), "government"),
    (re.compile(r"\bdept\.?(?=\s|\Z)", re.IGNORECASE), "department"),
    (re.compile(r"\byrs\b", re.IGNORECASE), "years"),
    (re.compile(r"\byr\b", re.IGNORECASE), "year"),
    (re.compile(r"\bR&D\b"), "research and development"),
    (re.compile(r"\b(?:y-o-y|YoY)\b"), "year on year"),
    (re.compile(r"\b(?:q-o-q|QoQ)\b"), "quarter on quarter"),
    (re.compile(r"\b(?:m-o-m|MoM)\b"), "month on month"),
    (re.compile(r"\bMr\.(?=\s)"), "Mr"),
    (re.compile(r"\bMrs\.(?=\s)"), "Mrs"),
    (re.compile(r"\bMs\.(?=\s)"), "Ms"),
    (re.compile(r"\bDr\.(?=\s)"), "Dr"),
    (re.compile(r"\bProf\.(?=\s)"), "Professor"),
    (re.compile(r"\bJan\.(?=\s)"), "January"),
    (re.compile(r"\bFeb\.(?=\s)"), "February"),
    (re.compile(r"\bMar\.(?=\s)"), "March"),
    (re.compile(r"\bApr\.(?=\s)"), "April"),
    (re.compile(r"\bAug\.(?=\s)"), "August"),
    (re.compile(r"\bSept?\.(?=\s)"), "September"),
    (re.compile(r"\bOct\.(?=\s)"), "October"),
    (re.compile(r"\bNov\.(?=\s)"), "November"),
    (re.compile(r"\bDec\.(?=\s)"), "December"),
    (re.compile(r"\s&\s"), " and "),
)

_SPOKEN_OUTLETS: dict[str, str] = {
    "ft": "the Financial Times",
    "ft edit": "the Financial Times",
    "bbc": "the BBC",
    "guardian": "the Guardian",
    "dw": "Deutsche Welle",
    "times": "the Times",
    "economist": "the Economist",
}

_PLACE_TRANSITIONS: tuple[str, ...] = (
    "Turning to {place}, from {outlet}.",
    "In {place}, {outlet} reports.",
    "From {place}, via {outlet}.",
    "Next, in {place}, from {outlet}.",
    "Elsewhere, in {place}, via {outlet}.",
    "Moving to {place}, from {outlet}.",
    "And in {place}, {outlet} reports.",
)

_GENERIC_TRANSITIONS: tuple[str, ...] = (
    "Next, from {outlet}.",
    "Turning to other news, from {outlet}.",
    "Meanwhile, {outlet} reports.",
    "Elsewhere, from {outlet}.",
    "Moving on, via {outlet}.",
    "Also making headlines, from {outlet}.",
    "And finally in our main stories, from {outlet}.",
)


class AudioError(RuntimeError):
    """Raised when TTS configuration, synthesis, or audio persistence fails."""


@dataclass(frozen=True)
class AudioResult:
    date: str
    script: str
    audio_path: Path | None
    meta_path: Path | None
    meta: dict[str, object] | None
    skipped: bool = False


@dataclass(frozen=True)
class Episode:
    date: str
    filename: str
    path: Path
    mime_type: str
    size_bytes: int
    duration_seconds: int
    published: datetime
    title: str
    description: str
    voice: str


def _valid_date(day: str) -> date | None:
    if not isinstance(day, str) or not _DATE_RE.match(day):
        return None
    try:
        return date.fromisoformat(day)
    except ValueError:
        return None


def parse_audio_filename(filename: str) -> tuple[str, str] | None:
    """Strictly parse `<YYYY-MM-DD>.<ext>` (zero path traversal, real calendar date)."""
    if not isinstance(filename, str):
        return None
    m = _AUDIO_FILENAME_RE.match(filename)
    if not m:
        return None
    day, ext = m.group(1), m.group(2)
    if _valid_date(day) is None:
        return None
    return day, ext


def audio_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "audio"


def resolve_audio_file(data_dir: Path, filename: str) -> tuple[Path, str] | None:
    """Resolve an audio filename safely inside DATA_DIR/audio/ or return None."""
    parsed = parse_audio_filename(filename)
    if parsed is None:
        return None
    _, ext = parsed
    root = audio_dir(data_dir)
    if not root.is_dir():
        return None
    try:
        resolved_root = root.resolve()
        candidate = (root / filename).resolve()
    except OSError:
        return None
    if candidate.parent != resolved_root or not candidate.is_file():
        return None
    return candidate, SUPPORTED_FORMATS[ext]


def find_audio(data_dir: Path, day: str) -> Path | None:
    """Return the audio file path for `day` if a non-empty episode exists on disk."""
    if _valid_date(day) is None:
        return None
    root = audio_dir(data_dir)
    if not root.is_dir():
        return None
    meta = load_meta(data_dir, day)
    order: list[str] = []
    if meta and isinstance(meta.get("format"), str) and meta["format"] in SUPPORTED_FORMATS:
        order.append(str(meta["format"]))
    for ext in _FORMAT_PRIORITY:
        if ext not in order:
            order.append(ext)
    for ext in order:
        candidate = root / f"{day}.{ext}"
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def audio_url_for(data_dir: Path, day: str) -> str:
    """Relative `/audio/<YYYY-MM-DD>.<ext>` URL when an episode exists, else empty string."""
    path = find_audio(data_dir, day)
    return f"/audio/{path.name}" if path is not None else ""


def load_meta(data_dir: Path, day: str) -> dict[str, object] | None:
    if _valid_date(day) is None:
        return None
    path = audio_dir(data_dir) / f"{day}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("Ignoring corrupt audio metadata %s: %s", path, exc)
        return None


def _replace_currency_mag(match: re.Match[str]) -> str:
    symbol, amount, mag_raw, next_word = match.group(1), match.group(2), match.group(3), match.group(4)
    singular, plural = _CURRENCY_NAMES[symbol]
    magnitude = _MAG_NAMES[mag_raw.lower()]
    is_modifier = bool(next_word and next_word.lower() not in _CURRENCY_PLURAL_FOLLOWERS)
    unit = singular if is_modifier else plural
    return f"{amount} {magnitude} {unit}"


def _replace_currency_plain(match: re.Match[str]) -> str:
    symbol, amount = match.group(1), match.group(2)
    singular, plural = _CURRENCY_NAMES[symbol]
    unit = singular if amount == "1" else plural
    return f"{amount} {unit}"


def clean_spoken_text(text: str) -> str:
    """Strip URLs, markdown and HTML, and expand abbreviations into calm British spoken prose."""
    if not text:
        return ""
    s = str(text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = _URL_RE.sub("", s)
    s = _MD_PREFIX_RE.sub("", s)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = _MD_STRIKE_RE.sub(r"\1", s)
    for _ in range(2):
        s = _MD_EMPH_RE.sub(r"\2", s)
    s = _EMPTY_PARENS_RE.sub("", s)

    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = s.replace("\u2026", "...")
    s = re.sub(r"\s*[\u2014\u2013]\s*", lambda m: ", " if " " in m.group(0) else "-", s)

    s = _CURRENCY_MAG_RE.sub(_replace_currency_mag, s)
    s = _CURRENCY_PLAIN_RE.sub(_replace_currency_plain, s)
    for pattern, repl in _NUM_UNIT_RULES:
        s = pattern.sub(repl, s)
    for pattern, replacement in _ABBREV_RULES:
        s = pattern.sub(replacement, s)

    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = " ".join(s.split())
    return s.strip()


def _sentence(text: str) -> str:
    cleaned = clean_spoken_text(text)
    if not cleaned:
        return ""
    tail = cleaned.rstrip("\"'")
    if not tail or tail[-1] not in ".!?":
        cleaned += "."
    return cleaned


def _spoken_outlet(source: str, via: str = "") -> str:
    raw = (via or source or "").strip()
    if not raw:
        return "our sources"
    key = raw.lower()
    if key in _SPOKEN_OUTLETS:
        return _SPOKEN_OUTLETS[key]
    return clean_spoken_text(raw)


def _spoken_place(place: str) -> str:
    cleaned = clean_spoken_text(place)
    if cleaned.startswith(("Strait of ", "Gulf of ", "Sea of ", "United States", "United Kingdom", "Netherlands", "Philippines")):
        return f"the {cleaned}"
    return cleaned


def _spoken_date(day_str: str) -> tuple[str, bool]:
    d = _valid_date(day_str)
    if d is None:
        return day_str, False
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%B')}", d.weekday() >= 5


def _story_paragraph(intro: str, story: Story) -> str:
    parts = [intro]
    headline = _sentence(story.headline)
    summary = _sentence(story.summary)
    if headline:
        parts.append(headline)
    if summary and summary.lower() != headline.lower():
        parts.append(summary)
    return " ".join(parts)


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _trim_paragraph_to_budget(paragraph: str, budget: int, *, min_sentences: int = 1) -> str:
    if len(paragraph) <= budget:
        return paragraph
    if budget <= 0:
        return ""
    sentences = _SENTENCE_SPLIT_RE.split(paragraph.strip())
    picked: list[str] = []
    used = 0
    for sent in sentences:
        add = len(sent) + (1 if picked else 0)
        if used + add > budget:
            break
        picked.append(sent)
        used += add
    if len(picked) < min_sentences:
        return ""
    return " ".join(picked)


def _trim_script(paragraphs: list[str], max_chars: int) -> str:
    """Keep compiled script within `max_chars`, trimming cleanly at paragraph/sentence boundaries."""
    full = "\n\n".join(paragraphs) + "\n"
    if max_chars <= 0 or len(full) <= max_chars:
        return full
    if len(paragraphs) == 1:
        trimmed = _trim_paragraph_to_budget(paragraphs[0], max_chars - 1)
        if not trimmed:
            trimmed = paragraphs[0][: max(0, max_chars - 1)].rstrip()
        return trimmed + "\n"

    opener = paragraphs[0]
    closer = paragraphs[-1]
    middle = paragraphs[1:-1]
    base_len = len(opener) + len(closer) + 3  # "\n\n" + "\n"
    if base_len > max_chars:
        avail = max_chars - 1
        trimmed = _trim_paragraph_to_budget(f"{opener} {closer}", avail)
        if not trimmed:
            trimmed = opener[:avail].rstrip()
        return trimmed + "\n"

    kept: list[str] = [opener]
    remaining = max_chars - base_len
    for para in middle:
        needed = len(para) + 2  # "\n\n" separator
        if needed <= remaining:
            kept.append(para)
            remaining -= needed
        else:
            partial = _trim_paragraph_to_budget(para, remaining - 2, min_sentences=2)
            if partial:
                kept.append(partial)
            break
    kept.append(closer)
    return "\n\n".join(kept) + "\n"


def compile_script(brief: Brief, *, max_chars: int = MAX_SCRIPT_CHARS) -> str:
    """Compile a daily Brief into a calm 3-5 minute British-English newsreader script."""
    spoken_day, is_weekend = _spoken_date(brief.date)
    paragraphs: list[str] = []

    if not brief.stories and not brief.lines and not brief.reads:
        paragraphs.append(f"Good morning. This is your Morning Brief for {spoken_day}.")
        paragraphs.append("There is nothing new to report since the last brief.")
        paragraphs.append("We will be back with the next edition tomorrow morning. Have a good day.")
        return _trim_script(paragraphs, max_chars)

    opener = f"Good morning. This is your Morning Brief for {spoken_day}."
    if not brief.writer and brief.stories:
        opener += " Today's edition is compiled directly from the outlets' headlines."
    paragraphs.append(opener)

    word_count = len(opener.split())
    wrap_items: list[str] = []

    if brief.stories:
        lead = brief.stories[0]
        lead_outlet = _spoken_outlet(lead.source, lead.via)
        if lead.place:
            lead_intro = f"Our lead story this morning, from {_spoken_place(lead.place)}, reported by {lead_outlet}."
        else:
            lead_intro = f"Our lead story this morning, reported by {lead_outlet}."
        lead_para = _story_paragraph(lead_intro, lead)
        paragraphs.append(lead_para)
        word_count += len(lead_para.split())

        weighed = any(s.weight for s in brief.stories)
        remaining = brief.stories[1:]
        if weighed:
            primary = [s for s in remaining if s.weight >= 3]
            secondary = [s for s in remaining if s.weight < 3]
        else:
            primary = remaining[:5]
            secondary = remaining[5:8]

        place_idx = 0
        generic_idx = 0
        overflow: list[Story] = []
        for s in primary:
            if place_idx + generic_idx >= MAX_MAIN_STORIES or word_count >= MAX_BODY_WORDS:
                overflow.append(s)
                continue
            outlet = _spoken_outlet(s.source, s.via)
            if s.place:
                tpl = _PLACE_TRANSITIONS[place_idx % len(_PLACE_TRANSITIONS)]
                place_idx += 1
                intro = tpl.format(place=_spoken_place(s.place), outlet=outlet)
            else:
                tpl = _GENERIC_TRANSITIONS[generic_idx % len(_GENERIC_TRANSITIONS)]
                generic_idx += 1
                intro = tpl.format(outlet=outlet)
            para = _story_paragraph(intro, s)
            paragraphs.append(para)
            word_count += len(para.split())

        for extra in [*overflow, *secondary][:3]:
            line = _sentence(extra.headline)
            if line:
                wrap_items.append(line)

    for ln in brief.lines[:6]:
        line = _sentence(ln.text)
        if line:
            wrap_items.append(line)

    if wrap_items:
        selected_wrap: list[str] = []
        for item in wrap_items:
            if word_count + len(item.split()) > MAX_WRAP_WORDS and selected_wrap:
                break
            selected_wrap.append(item)
            word_count += len(item.split())
        if selected_wrap:
            paragraphs.append("Also today, in brief. " + " ".join(selected_wrap))

    if brief.reads and word_count < 650:
        read_parts: list[str] = []
        for rd in brief.reads[:2]:
            title = clean_spoken_text(rd.headline).rstrip(".!?")
            if not title:
                continue
            outlet = _spoken_outlet(rd.source, rd.via)
            piece = f"{title}, from {outlet}."
            note = _sentence(rd.note)
            if note and word_count + len(piece.split()) + len(note.split()) <= MAX_WRAP_WORDS:
                piece = f"{piece} {note}"
            if word_count + len(piece.split()) > MAX_WRAP_WORDS and read_parts:
                break
            read_parts.append(piece)
            word_count += len(piece.split())
        if read_parts:
            lead_in = (
                "And for the weekend, if you have a few minutes to spare."
                if is_weekend
                else "And for later, if you have a few minutes."
            )
            paragraphs.append(lead_in + " " + " ".join(read_parts))

    paragraphs.append(
        f"That is your Morning Brief for {spoken_day}. "
        "Full links to every story are waiting on your Morning Brief page. Have a good morning."
    )
    return _trim_script(paragraphs, max_chars)


def estimate_duration_seconds(script: str, wpm: int = WORDS_PER_MINUTE) -> int:
    words = len(script.split())
    if words <= 0:
        return 0
    return max(1, round(words / max(1, wpm) * 60))


def _wav_duration_seconds(source: Path | bytes) -> int | None:
    try:
        target = str(source) if isinstance(source, Path) else io.BytesIO(source)
        with wave.open(target, "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if frames > 0 and rate > 0:
                return max(1, round(frames / rate))
    except (wave.Error, EOFError, OSError):
        return None
    return None


_MP3_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MP3_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MP3_BITRATES_V1_L2 = (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0)
_MP3_BITRATES_V1_L1 = (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0)
_MP3_BITRATES_V2_L1 = (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0)
_MP3_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG 1
    2: (22050, 24000, 16000),  # MPEG 2
    0: (11025, 12000, 8000),   # MPEG 2.5
}


def _mp3_duration_seconds(path: Path) -> int | None:
    """Lightweight stdlib MP3 duration parser supporting Xing/Info VBR and CBR frames."""
    try:
        file_size = path.stat().st_size
        if file_size < 4:
            return None
        with open(path, "rb") as fh:
            head10 = fh.read(10)
            audio_start = 0
            if len(head10) == 10 and head10[:3] == b"ID3":
                # Syncsafe 28-bit ID3v2 tag size
                tag_size = (
                    ((head10[6] & 0x7F) << 21)
                    | ((head10[7] & 0x7F) << 14)
                    | ((head10[8] & 0x7F) << 7)
                    | (head10[9] & 0x7F)
                )
                audio_start = 10 + tag_size + (10 if (head10[5] & 0x10) else 0)
            fh.seek(audio_start)
            buf = fh.read(65536)
            has_id3v1 = False
            if file_size >= 128:
                fh.seek(file_size - 128)
                has_id3v1 = fh.read(3) == b"TAG"
    except OSError:
        return None

    limit = len(buf) - 4
    pos = 0
    while pos <= limit:
        if buf[pos] != 0xFF or (buf[pos + 1] & 0xE0) != 0xE0:
            pos += 1
            continue
        b1, b2, b3 = buf[pos + 1], buf[pos + 2], buf[pos + 3]
        ver = (b1 >> 3) & 0x03
        layer = (b1 >> 1) & 0x03
        br_idx = (b2 >> 4) & 0x0F
        sr_idx = (b2 >> 2) & 0x03
        if ver == 1 or layer == 0 or br_idx in (0, 15) or sr_idx == 3:
            pos += 1
            continue
        sample_rate = _MP3_SAMPLE_RATES[ver][sr_idx]
        if ver == 3:
            bitrate_kbps = (
                _MP3_BITRATES_V1_L3[br_idx]
                if layer == 1
                else (_MP3_BITRATES_V1_L2[br_idx] if layer == 2 else _MP3_BITRATES_V1_L1[br_idx])
            )
        else:
            bitrate_kbps = _MP3_BITRATES_V2_L1[br_idx] if layer == 3 else _MP3_BITRATES_V2_L3[br_idx]
        if bitrate_kbps <= 0:
            pos += 1
            continue

        # Check for Xing/Info VBR header in Layer III first frame (accounting for optional 2-byte CRC).
        if layer == 1:
            is_mono = ((b3 >> 6) & 0x03) == 3
            crc_offset = 2 if (b1 & 0x01) == 0 else 0
            if ver == 3:
                xing_off = pos + (21 if is_mono else 36) + crc_offset
                samples_per_frame = 1152
            else:
                xing_off = pos + (13 if is_mono else 21) + crc_offset
                samples_per_frame = 576
            if xing_off + 12 <= len(buf) and buf[xing_off : xing_off + 4] in (b"Xing", b"Info"):
                flags = struct.unpack(">I", buf[xing_off + 4 : xing_off + 8])[0]
                if flags & 0x01:
                    frames = struct.unpack(">I", buf[xing_off + 8 : xing_off + 12])[0]
                    if frames > 0:
                        return max(1, round(frames * samples_per_frame / sample_rate))

        audio_bytes = file_size - (audio_start + pos) - (128 if has_id3v1 else 0)
        if audio_bytes <= 0:
            return None
        return max(1, round((audio_bytes * 8) / (bitrate_kbps * 1000)))
    return None


def _ogg_duration_seconds(path: Path) -> int | None:
    """Lightweight stdlib Ogg (Opus / Vorbis) duration parser using identification header + final granule."""
    try:
        file_size = path.stat().st_size
        if file_size < 32:
            return None
        with open(path, "rb") as fh:
            head = fh.read(4096)
            if len(head) < 27 or not head.startswith(b"OggS"):
                return None
            serial = head[14:18]
            sample_rate = 0
            pre_skip = 0
            opus_idx = head.find(b"OpusHead")
            if opus_idx != -1 and opus_idx + 16 <= len(head):
                sample_rate = 48000
                pre_skip = struct.unpack("<H", head[opus_idx + 10 : opus_idx + 12])[0]
            else:
                vorbis_idx = head.find(b"\x01vorbis")
                if vorbis_idx != -1 and vorbis_idx + 16 <= len(head):
                    sample_rate = struct.unpack("<I", head[vorbis_idx + 12 : vorbis_idx + 16])[0]
            if sample_rate <= 0:
                return None

            tail_start = max(0, file_size - 65536)
            fh.seek(tail_start)
            tail = fh.read(file_size - tail_start)
    except OSError:
        return None

    granule = -1
    search_end = len(tail)
    while True:
        idx = tail.rfind(b"OggS", 0, search_end)
        if idx == -1:
            break
        if idx + 27 <= len(tail) and tail[idx + 4] == 0 and tail[idx + 14 : idx + 18] == serial:
            cand = struct.unpack("<q", tail[idx + 6 : idx + 14])[0]
            if cand > 0:
                granule = cand
                break
        search_end = idx
    if granule <= pre_skip:
        return None
    return max(1, round((granule - pre_skip) / sample_rate))


def _audio_duration_seconds(path: Path, fmt: str) -> int | None:
    if fmt == "wav":
        return _wav_duration_seconds(path)
    if fmt == "mp3":
        return _mp3_duration_seconds(path)
    if fmt == "ogg":
        return _ogg_duration_seconds(path)
    return None


def validate_tts_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise AudioError("TTS_URL is not configured; set TTS_URL or use --script-only")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise AudioError(f"TTS_URL contains invalid characters: {cleaned!r}")
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
        raise AudioError(f"TTS_URL must be an http(s) URL, got {cleaned!r}")
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects on TTS calls so Authorization headers can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise AudioError(f"TTS server attempted a redirect (HTTP {code}), which is blocked")


_TTS_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _validate_response_content_type(content_type: str | None) -> None:
    base = (content_type or "").split(";", 1)[0].strip().lower()
    if not base:
        return
    if base.startswith("text/") or base in {"application/json", "application/xml", "application/xhtml+xml"} or base.endswith(("+json", "+xml")):
        raise AudioError(f"TTS server returned non-audio Content-Type {base!r}")


def _validate_audio_magic(head: bytes, fmt: str) -> None:
    if fmt == "wav":
        ok = len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    elif fmt == "ogg":
        ok = len(head) >= 4 and head[:4] == b"OggS"
    elif fmt == "mp3":
        ok = (len(head) >= 3 and head[:3] == b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    else:
        ok = False
    if not ok:
        raise AudioError(f"TTS server did not return valid {fmt} audio")


def _log_tts_http_error(exc: urllib.error.HTTPError, api_key: str) -> None:
    snippet = ""
    try:
        raw = exc.read(512)
        if raw:
            snippet = " ".join(raw.decode("utf-8", errors="replace").split())
            if api_key:
                snippet = snippet.replace(api_key, "[REDACTED]")
            snippet = snippet[:200]
    except Exception:
        snippet = ""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    if snippet:
        log.warning("TTS request failed with HTTP %d: %s", exc.code, snippet)
    else:
        log.warning("TTS request failed with HTTP %d", exc.code)


def _build_tts_request(
    script: str,
    tts_url: str,
    voice: str,
    audio_format: str,
    *,
    api_key: str = "",
    model: str = "tts-1",
) -> tuple[urllib.request.Request, str]:
    url = validate_tts_url(tts_url)
    fmt = audio_format.lower().strip()
    if fmt not in SUPPORTED_FORMATS:
        raise AudioError(f"Unsupported audio format: {audio_format!r}")
    payload = json.dumps({
        "model": model or "tts-1",
        "input": script,
        "voice": voice or "alloy",
        "response_format": fmt,
    }).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": f"{SUPPORTED_FORMATS[fmt]}, audio/*, */*",
        "User-Agent": "news-brief/audio",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return urllib.request.Request(url, data=payload, headers=headers, method="POST"), fmt


def synthesize(
    script: str,
    tts_url: str,
    voice: str = "alloy",
    audio_format: str = "mp3",
    timeout: float = DEFAULT_TTS_TIMEOUT,
    *,
    api_key: str = "",
    model: str = "tts-1",
) -> bytes:
    """POST spoken script to an OpenAI-compatible / Piper / Kokoro HTTP TTS endpoint."""
    req, fmt = _build_tts_request(script, tts_url, voice, audio_format, api_key=api_key, model=model)
    chunks: list[bytes] = []
    total = 0
    try:
        with _TTS_OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - operator's validated http(s) TTS endpoint
            if not 200 <= resp.status < 300:
                raise AudioError(f"TTS server returned HTTP {resp.status}")
            _validate_response_content_type(resp.headers.get("Content-Type"))
            while True:
                chunk = resp.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_AUDIO_BYTES:
                    raise AudioError(f"TTS response exceeded {MAX_AUDIO_BYTES} byte limit")
                chunks.append(chunk)
    except urllib.error.HTTPError as exc:
        code = exc.code
        _log_tts_http_error(exc, api_key)
        raise AudioError(f"TTS request failed with HTTP {code}") from exc
    except AudioError:
        raise
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
        raise AudioError(f"TTS request failed: {exc}") from exc
    data = b"".join(chunks)
    if not data:
        raise AudioError("TTS server returned an empty audio response")
    _validate_audio_magic(data[:16], fmt)
    return data


def _synthesize_to_file(
    dest: Path,
    script: str,
    tts_url: str,
    voice: str,
    audio_format: str,
    timeout: float,
    *,
    api_key: str = "",
    model: str = "tts-1",
) -> tuple[int, str, int]:
    """Stream TTS audio directly to a temp file in 64 KiB chunks, fsync, and atomically move into `dest`."""
    req, fmt = _build_tts_request(script, tts_url, voice, audio_format, api_key=api_key, model=model)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    hasher = hashlib.sha256()
    total = 0
    head = bytearray()
    magic_checked = False
    try:
        with os.fdopen(fd, "wb") as fh:
            try:
                with _TTS_OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - operator's validated http(s) TTS endpoint
                    if not 200 <= resp.status < 300:
                        raise AudioError(f"TTS server returned HTTP {resp.status}")
                    _validate_response_content_type(resp.headers.get("Content-Type"))
                    while True:
                        chunk = resp.read(_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_AUDIO_BYTES:
                            raise AudioError(f"TTS response exceeded {MAX_AUDIO_BYTES} byte limit")
                        if len(head) < 16:
                            head.extend(chunk[: 16 - len(head)])
                            if len(head) >= 12 and not magic_checked:
                                _validate_audio_magic(bytes(head), fmt)
                                magic_checked = True
                        hasher.update(chunk)
                        fh.write(chunk)
            except urllib.error.HTTPError as exc:
                code = exc.code
                _log_tts_http_error(exc, api_key)
                raise AudioError(f"TTS request failed with HTTP {code}") from exc
            except AudioError:
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
                raise AudioError(f"TTS request failed: {exc}") from exc
            if total == 0:
                raise AudioError("TTS server returned an empty audio response")
            if not magic_checked:
                _validate_audio_magic(bytes(head), fmt)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        mtime_ns = dest.stat().st_mtime_ns
        return total, hasher.hexdigest(), mtime_ns
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _prune_stale_temps(root: Path, max_age_seconds: float = _STALE_TMP_SECONDS) -> int:
    """Remove orphaned `.*.tmp` files older than `max_age_seconds` in `audio/`."""
    removed = 0
    cutoff = time.time() - max_age_seconds
    try:
        with os.scandir(root) as it:
            for entry in it:
                name = entry.name
                if not (name.startswith(".") and name.endswith(".tmp")):
                    continue
                try:
                    if entry.is_file() and entry.stat().st_mtime < cutoff:
                        Path(entry.path).unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        return 0
    return removed


def _call_synth_fn(
    fn: Callable[..., bytes],
    script: str,
    endpoint: str,
    voice: str,
    fmt: str,
    timeout: float,
    *,
    api_key: str,
    model: str,
) -> bytes:
    """Call `fn` with api_key/model kwargs when supported, keeping compatibility with 5-arg test fakes."""
    if fn is synthesize:
        return synthesize(script, endpoint, voice, fmt, timeout, api_key=api_key, model=model)
    kwargs: dict[str, object] = {}
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw or "api_key" in sig.parameters:
            kwargs["api_key"] = api_key
        if has_var_kw or "model" in sig.parameters:
            kwargs["model"] = model
    except (TypeError, ValueError):
        pass
    return fn(script, endpoint, voice, fmt, timeout, **kwargs)


def generate_audio(
    brief: Brief,
    cfg: Config,
    *,
    script_only: bool = False,
    force: bool = False,
    tts_url: str | None = None,
    voice: str | None = None,
    audio_format: str | None = None,
    timeout: float = DEFAULT_TTS_TIMEOUT,
    now: datetime | None = None,
    synthesize_fn: Callable[..., bytes] | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> AudioResult:
    """Compile and optionally synthesize and atomically store a daily audio briefing."""
    script = compile_script(brief)
    if script_only:
        return AudioResult(date=brief.date, script=script, audio_path=None, meta_path=None, meta=None, skipped=False)

    if _valid_date(brief.date) is None:
        raise AudioError(f"Invalid brief date: {brief.date!r}")

    fmt = (audio_format or cfg.tts_format or "mp3").lower().strip()
    if fmt not in SUPPORTED_FORMATS:
        raise AudioError(f"Unsupported audio format: {fmt!r}")
    chosen_voice = (voice if voice is not None else cfg.tts_voice) or "alloy"
    chosen_api_key = api_key if api_key is not None else str(getattr(cfg, "tts_api_key", "") or "")
    chosen_model = (model if model is not None else str(getattr(cfg, "tts_model", "tts-1") or "")) or "tts-1"

    root = audio_dir(cfg.data_dir)
    root.mkdir(parents=True, exist_ok=True)
    with file_lock(root / ".audio.lock"):
        _prune_stale_temps(root)
        if not force:
            existing = find_audio(cfg.data_dir, brief.date)
            if existing is not None:
                meta_path = root / f"{brief.date}.json"
                meta = load_meta(cfg.data_dir, brief.date) or {
                    "date": brief.date,
                    "format": existing.suffix.lstrip("."),
                    "filename": existing.name,
                    "bytes": existing.stat().st_size,
                    "duration_seconds": estimate_duration_seconds(script),
                    "generated_at": "",
                    "voice": chosen_voice,
                }
                return AudioResult(
                    date=brief.date,
                    script=script,
                    audio_path=existing,
                    meta_path=meta_path if meta_path.is_file() else None,
                    meta=meta,
                    skipped=True,
                )

        endpoint = validate_tts_url(tts_url if tts_url is not None else cfg.tts_url)
        audio_path = root / f"{brief.date}.{fmt}"
        meta_path = root / f"{brief.date}.json"

        if synthesize_fn is None:
            total_bytes, sha256_hex, mtime_ns = _synthesize_to_file(
                audio_path,
                script,
                endpoint,
                chosen_voice,
                fmt,
                timeout,
                api_key=chosen_api_key,
                model=chosen_model,
            )
        else:
            audio_bytes = _call_synth_fn(
                synthesize_fn,
                script,
                endpoint,
                chosen_voice,
                fmt,
                timeout,
                api_key=chosen_api_key,
                model=chosen_model,
            )
            if not audio_bytes:
                raise AudioError("TTS server returned an empty audio response")
            if len(audio_bytes) > MAX_AUDIO_BYTES:
                raise AudioError(f"TTS response exceeded {MAX_AUDIO_BYTES} byte limit")
            total_bytes = len(audio_bytes)
            sha256_hex = hashlib.sha256(audio_bytes).hexdigest()
            atomic_write_bytes(audio_path, audio_bytes)
            mtime_ns = audio_path.stat().st_mtime_ns

        etag = f'"{sha256_hex[:24]}"'
        duration = _audio_duration_seconds(audio_path, fmt) or estimate_duration_seconds(script)
        stamp = (now or datetime.now(cfg.tz)).astimezone(cfg.tz).isoformat(timespec="seconds")

        meta: dict[str, object] = {
            "date": brief.date,
            "format": fmt,
            "filename": audio_path.name,
            "bytes": total_bytes,
            "mtime_ns": mtime_ns,
            "sha256": sha256_hex,
            "etag": etag,
            "duration_seconds": duration,
            "generated_at": stamp,
            "voice": chosen_voice,
            "words": len(script.split()),
        }
        atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=1))
        for other_ext in SUPPORTED_FORMATS:
            if other_ext != fmt:
                (root / f"{brief.date}.{other_ext}").unlink(missing_ok=True)

    return AudioResult(
        date=brief.date,
        script=script,
        audio_path=audio_path,
        meta_path=meta_path,
        meta=meta,
        skipped=False,
    )


def format_itunes_duration(seconds: int) -> str:
    """Format duration as MM:SS (or HH:MM:SS when >= 1 hour) for <itunes:duration>."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _xml_safe(text: object) -> str:
    return _XML_CTRL.sub("", str(text))


def _short_date(day_str: str) -> str:
    d = _valid_date(day_str)
    if d is None:
        return day_str
    return f"{d.day} {d.strftime('%b')}"


def _parse_pub_datetime(brief: Brief | None, meta: dict[str, object] | None, path: Path, day: str) -> datetime:
    for raw in (brief.issued if brief else None, meta.get("generated_at") if meta else None):
        if isinstance(raw, str) and raw.strip():
            try:
                dt = datetime.fromisoformat(raw.strip())
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        d = _valid_date(day)
        if d is not None:
            return datetime(d.year, d.month, d.day, 7, 0, tzinfo=timezone.utc)
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def _episode_title(day: str, brief: Brief | None) -> str:
    when = _short_date(day)
    if brief and brief.stories:
        return f"Morning Brief, {when}: {brief.stories[0].headline}"
    return f"Morning Brief, {when}"


def _episode_description(brief: Brief | None) -> str:
    if brief is None:
        return "Daily morning audio briefing."
    if not brief.stories:
        return "Nothing new since the last brief."
    lead = brief.stories[0]
    lead_text = lead.summary or lead.headline
    if len(brief.stories) == 1:
        return lead_text
    more = ", ".join(s.headline for s in brief.stories[1:4])
    return f"{lead_text} Also: {more}." if more else lead_text


def list_episodes(data_dir: Path, store: Store | None = None, limit: int = DEFAULT_PODCAST_LIMIT) -> list[Episode]:
    """Discover generated audio episodes in DATA_DIR/audio/, newest first."""
    root = audio_dir(data_dir)
    if not root.is_dir():
        return []
    by_day: dict[str, dict[str, tuple[Path, int]]] = {}
    try:
        with os.scandir(root) as it:
            for entry in it:
                parsed = parse_audio_filename(entry.name)
                if parsed is None:
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if not entry.is_file() or st.st_size <= 0:
                    continue
                day, ext = parsed
                by_day.setdefault(day, {})[ext] = (Path(entry.path), st.st_size)
    except OSError:
        return []

    episodes: list[Episode] = []
    for day in sorted(by_day, reverse=True):
        exts = by_day[day]
        meta = load_meta(data_dir, day)
        chosen_ext = None
        if meta and isinstance(meta.get("format"), str) and meta["format"] in exts:
            chosen_ext = str(meta["format"])
        else:
            chosen_ext = next((e for e in _FORMAT_PRIORITY if e in exts), next(iter(exts)))
        path, size_bytes = exts[chosen_ext]
        brief = store.load(day) if store is not None else None
        raw_dur = meta.get("duration_seconds") if meta else None
        if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and raw_dur > 0:
            duration = int(round(raw_dur))
        elif brief is not None:
            duration = estimate_duration_seconds(compile_script(brief))
        else:
            duration = 0
        voice = str(meta.get("voice") or "") if meta else ""
        episodes.append(Episode(
            date=day,
            filename=path.name,
            path=path,
            mime_type=SUPPORTED_FORMATS[chosen_ext],
            size_bytes=size_bytes,
            duration_seconds=duration,
            published=_parse_pub_datetime(brief, meta, path, day),
            title=_episode_title(day, brief),
            description=_episode_description(brief),
            voice=voice,
        ))
        if len(episodes) >= limit:
            break
    return episodes


def _safe_base_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    parts = urlsplit(cleaned)
    if parts.scheme.lower() in {"http", "https"} and parts.netloc and parts.hostname:
        return cleaned
    return ""


def podcast_feed(
    data_dir: Path,
    store: Store | None = None,
    base_url: str = "",
    limit: int = DEFAULT_PODCAST_LIMIT,
    *,
    cfg: Config | None = None,
) -> bytes:
    """Build a valid RSS 2.0 + iTunes private podcast feed for generated audio episodes."""
    raw_base = base_url or (cfg.brief_url if cfg is not None else "")
    base = _safe_base_url(raw_base)
    home_url = f"{base}/" if base else "/"
    self_url = f"{base}/podcast.xml" if base else "/podcast.xml"
    image_url = f"{base}/icon-192.png" if base else "/icon-192.png"

    episodes = list_episodes(data_dir, store=store, limit=limit)

    rss = ET.Element("rss", {"version": "2.0", "xmlns:atom": ATOM_NS})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Morning Brief"
    ET.SubElement(channel, "link").text = home_url
    ET.SubElement(channel, "description").text = "A calm daily morning audio briefing of world news."
    ET.SubElement(channel, "language").text = "en-gb"
    ET.SubElement(channel, "generator").text = "news-brief"
    ET.SubElement(
        channel,
        "atom:link",
        {"href": self_url, "rel": "self", "type": "application/rss+xml"},
    )
    if episodes:
        ET.SubElement(channel, "lastBuildDate").text = format_datetime(episodes[0].published)

    ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = "Morning Brief"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}summary").text = "A calm daily morning audio briefing of world news."
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "false"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}type").text = "episodic"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}block").text = "yes"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}image", {"href": image_url})
    cat = ET.SubElement(channel, f"{{{ITUNES_NS}}}category", {"text": "News"})
    ET.SubElement(cat, f"{{{ITUNES_NS}}}category", {"text": "Daily News"})

    for ep in episodes:
        item = ET.SubElement(channel, "item")
        enclosure_url = f"{base}/audio/{ep.filename}" if base else f"/audio/{ep.filename}"
        page_url = f"{base}/{ep.date}" if base else f"/{ep.date}"
        title = _xml_safe(ep.title)
        desc = _xml_safe(ep.description)

        ET.SubElement(item, "title").text = title
        ET.SubElement(item, "link").text = page_url
        ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = f"urn:news-brief:audio:{ep.date}"
        ET.SubElement(item, "pubDate").text = format_datetime(ep.published)
        ET.SubElement(item, "description").text = desc
        ET.SubElement(
            item,
            "enclosure",
            {"url": enclosure_url, "length": str(ep.size_bytes), "type": ep.mime_type},
        )
        ET.SubElement(item, f"{{{ITUNES_NS}}}title").text = title
        ET.SubElement(item, f"{{{ITUNES_NS}}}summary").text = desc
        ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = format_itunes_duration(ep.duration_seconds)
        ET.SubElement(item, f"{{{ITUNES_NS}}}explicit").text = "false"
        ET.SubElement(item, f"{{{ITUNES_NS}}}episodeType").text = "full"

    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


_STRICT_ETAG_RE = re.compile(r'\A"[0-9a-fA-F]{8,64}"\Z')


def _sidecar_matches_path(meta: dict[str, object], path: Path) -> bool:
    expected_name = path.name
    expected_ext = path.suffix.lstrip(".").lower()
    fname = meta.get("filename")
    fmt = meta.get("format")
    matched = False
    if fname is not None:
        if not isinstance(fname, str) or fname != expected_name:
            return False
        matched = True
    if fmt is not None:
        if not isinstance(fmt, str) or fmt.lower() != expected_ext:
            return False
        matched = True
    return matched


def _meta_etag_match(
    meta: dict[str, object] | None,
    size_bytes: int,
    mtime_ns: int,
    *,
    path: Path | None = None,
) -> str | None:
    if not isinstance(meta, dict):
        return None
    if path is not None and not _sidecar_matches_path(meta, path):
        return None
    etag = meta.get("etag")
    if not isinstance(etag, str) or not _STRICT_ETAG_RE.match(etag):
        return None
    raw_bytes = meta.get("bytes")
    if not isinstance(raw_bytes, int) or isinstance(raw_bytes, bool) or raw_bytes != size_bytes:
        return None
    raw_mtime = meta.get("mtime_ns")
    if not isinstance(raw_mtime, int) or isinstance(raw_mtime, bool) or raw_mtime != mtime_ns:
        return None
    return etag


def _load_sidecar_for_path(path: Path) -> dict[str, object] | None:
    parsed = parse_audio_filename(path.name)
    if parsed is None:
        return None
    day, _ = parsed
    meta_path = path.with_name(f"{day}.json")
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not _sidecar_matches_path(raw, path):
            return None
        return raw
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def cached_etag(path: Path, meta: dict[str, object] | None = None) -> str:
    """Return strong ETag from sidecar metadata when `(bytes, mtime_ns)` matches, else hash `path`."""
    st = path.stat()
    sidecar = meta if meta is not None else _load_sidecar_for_path(path)
    hit = _meta_etag_match(sidecar, st.st_size, st.st_mtime_ns, path=path)
    if hit is not None:
        return hit
    with open(path, "rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()[:24]
    return f'"{digest}"'


def file_etag(path: Path) -> str:
    """Strong ETag for a media file (RFC 9110 compatible with If-Range and If-None-Match)."""
    return cached_etag(path)


def stream_etag(fh: object) -> str:
    """Strong ETag from an open binary file handle, using sidecar cache when valid and rewinding to 0."""
    name = getattr(fh, "name", None)
    fileno = getattr(fh, "fileno", None)
    if isinstance(name, (str, os.PathLike)) and callable(fileno):
        try:
            path = Path(name)
            st = os.fstat(fileno())
            hit = _meta_etag_match(_load_sidecar_for_path(path), st.st_size, st.st_mtime_ns, path=path)
            if hit is not None:
                fh.seek(0)  # type: ignore[attr-defined]
                return hit
        except (OSError, ValueError):
            pass
    fh.seek(0)  # type: ignore[attr-defined]
    digest = hashlib.file_digest(fh, "sha256").hexdigest()[:24]  # type: ignore[arg-type]
    fh.seek(0)  # type: ignore[attr-defined]
    return f'"{digest}"'


def parse_byte_range(header: str | None, total_size: int) -> tuple[int, int] | str | None:
    """Parse a single HTTP `Range: bytes=...` header per RFC 9110.

    Returns:
      - `(start, end)` inclusive byte range when valid and satisfiable
      - `"unsatisfiable"` when syntax is valid `bytes=` but out of bounds (HTTP 416)
      - `None` when absent, non-bytes, malformed, or multi-range (serve full 200 OK)
    """
    if not header:
        return None
    raw = header.strip()
    if "=" not in raw:
        return None
    unit, spec = raw.split("=", 1)
    if unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if not spec or "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    if not start_s and not end_s:
        return None
    try:
        if not start_s:
            # Suffix range: bytes=-N
            suffix = int(end_s)
            if suffix < 0 or end_s.startswith("+"):
                return None
            if total_size <= 0 or suffix == 0:
                return "unsatisfiable"
            start = max(0, total_size - suffix)
            return start, total_size - 1
        start = int(start_s)
        if start < 0 or start_s.startswith("+"):
            return None
        if not end_s:
            # Open-ended range: bytes=N-
            if total_size <= 0 or start >= total_size:
                return "unsatisfiable"
            return start, total_size - 1
        end = int(end_s)
        if end < 0 or end_s.startswith("+"):
            return None
        if total_size <= 0 or start >= total_size or start > end:
            return "unsatisfiable"
        return start, min(end, total_size - 1)
    except ValueError:
        return None
