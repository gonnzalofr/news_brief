"""Morning audio briefing: newsreader script compiler, TTS synthesis, atomic audio storage,
HTTP Range helper, and private RSS 2.0 + iTunes podcast feed (/podcast.xml)."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import logging
import os
import re
import tempfile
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
from .store import Store, file_lock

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


def compile_script(brief: Brief) -> str:
    """Compile a daily Brief into a calm 3-5 minute British-English newsreader script."""
    spoken_day, is_weekend = _spoken_date(brief.date)
    paragraphs: list[str] = []

    if not brief.stories and not brief.lines and not brief.reads:
        paragraphs.append(f"Good morning. This is your Morning Brief for {spoken_day}.")
        paragraphs.append("There is nothing new to report since the last brief.")
        paragraphs.append("We will be back with the next edition tomorrow morning. Have a good day.")
        return "\n\n".join(paragraphs) + "\n"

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
    return "\n\n".join(paragraphs) + "\n"


def estimate_duration_seconds(script: str, wpm: int = WORDS_PER_MINUTE) -> int:
    words = len(script.split())
    if words <= 0:
        return 0
    return max(1, round(words / max(1, wpm) * 60))


def _wav_duration_seconds(data: bytes) -> int | None:
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if frames > 0 and rate > 0:
                return max(1, round(frames / rate))
    except (wave.Error, EOFError, OSError):
        return None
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
    url = validate_tts_url(tts_url)
    fmt = audio_format.lower().strip()
    if fmt not in SUPPORTED_FORMATS:
        raise AudioError(f"Unsupported audio format: {audio_format!r}")
    payload = json.dumps({
        "model": model,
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
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator's validated http(s) TTS endpoint
            if not 200 <= resp.status < 300:
                raise AudioError(f"TTS server returned HTTP {resp.status}")
            data = resp.read(MAX_AUDIO_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        raise AudioError(f"TTS request failed with HTTP {code}") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
        raise AudioError(f"TTS request failed: {exc}") from exc
    if not data:
        raise AudioError("TTS server returned an empty audio response")
    if len(data) > MAX_AUDIO_BYTES:
        raise AudioError(f"TTS response exceeded {MAX_AUDIO_BYTES} byte limit")
    return data


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_text_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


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
    synthesize_fn: Callable[[str, str, str, str, float], bytes] | None = None,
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

    root = audio_dir(cfg.data_dir)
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
    synth = synthesize_fn or synthesize
    audio_bytes = synth(script, endpoint, chosen_voice, fmt, timeout)
    if not audio_bytes:
        raise AudioError("TTS server returned an empty audio response")

    duration = (_wav_duration_seconds(audio_bytes) if fmt == "wav" else None) or estimate_duration_seconds(script)
    stamp = (now or datetime.now(cfg.tz)).astimezone(cfg.tz).isoformat(timespec="seconds")

    root.mkdir(parents=True, exist_ok=True)
    audio_path = root / f"{brief.date}.{fmt}"
    meta_path = root / f"{brief.date}.json"
    meta: dict[str, object] = {
        "date": brief.date,
        "format": fmt,
        "filename": audio_path.name,
        "bytes": len(audio_bytes),
        "duration_seconds": duration,
        "generated_at": stamp,
        "voice": chosen_voice,
        "words": len(script.split()),
    }

    with file_lock(root / ".audio.lock"):
        _write_bytes_atomic(audio_path, audio_bytes)
        _write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=1))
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


def podcast_feed(
    data_dir: Path,
    store: Store | None = None,
    base_url: str = "",
    limit: int = DEFAULT_PODCAST_LIMIT,
) -> bytes:
    """Build a valid RSS 2.0 + iTunes private podcast feed for generated audio episodes."""
    base = base_url.rstrip("/")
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


def file_etag(path: Path) -> str:
    """Strong ETag for a media file (RFC 9110 compatible with If-Range and If-None-Match)."""
    with open(path, "rb") as fh:
        return stream_etag(fh)


def stream_etag(fh: object) -> str:
    """Strong ETag from an open binary file handle, rewinding it to offset 0 afterwards."""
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
