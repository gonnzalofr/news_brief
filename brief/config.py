"""Settings, all from the environment. `.env.example` lists every one with a comment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The outlets and their feeds. SOURCES_FILE points at another copy to change them without a rebuild.
DEFAULT_SOURCES = Path(__file__).resolve().parent / "sources.toml"
ACCESS = ("free", "paywalled")


@dataclass(frozen=True)
class Source:
    """One outlet, as sources.toml has it."""

    name: str  # shown next to each item: "BBC", "FT"
    feeds: tuple[tuple[str, str], ...]  # (section, url)
    access: str = "free"  # "free", or "paywalled": only items in `unlocked` open in full
    unlocked: str = ""  # a feed whose items the reader's subscription opens (FT Edit)
    unlocked_label: str = ""  # how those items are shown: "FT Edit"


@dataclass(frozen=True)
class Config:
    tz: ZoneInfo
    run_at: time
    data_dir: Path
    sources: tuple[Source, ...]
    anthropic_key: str
    anthropic_model: str
    anthropic_effort: str
    gemini_key: str
    gemini_model: str
    openai_key: str
    openai_model: str
    ntfy_url: str
    ntfy_token: str
    brief_url: str
    host: str
    port: int
    tweaks: bool
    # "internal": `serve` writes the brief itself at BRIEF_TIME. "external": an agent does it
    # with `fetch` and `ingest`, and `serve` only serves the pages.
    mode: str = "internal"
    # The first brief, or one after a gap, covers at most this many hours.
    max_window_hours: int = 72
    tts_url: str = ""
    tts_voice: str = "alloy"
    tts_format: str = "mp3"
    tts_api_key: str = ""
    tts_model: str = "tts-1"
    tts_auto: bool = False


class ConfigError(ValueError):
    pass


def _has_ctrl(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _time(value: str) -> time:
    try:
        hh, mm = value.split(":")
        return time(int(hh), int(mm))
    except ValueError as exc:
        raise ConfigError(f"BRIEF_TIME must be HH:MM, got {value!r}") from exc


def _urlsplit_safe(url: str, msg: str):
    try:
        return urlsplit(url)
    except ValueError as exc:
        raise ConfigError(msg) from exc


def _https(url: object, where: str) -> str:
    if not isinstance(url, str):
        raise ConfigError(f"{where} must be a feed URL, got {url!r}")
    cleaned = url.strip()
    parts = _urlsplit_safe(cleaned, f"{where} must be a feed URL, got {url!r}")
    if parts.scheme.lower() not in {"https", "http"} or not parts.netloc or not parts.hostname:
        raise ConfigError(f"{where} must be a feed URL, got {url!r}")
    return cleaned


def load_sources(path: Path) -> tuple[Source, ...]:
    """The outlets in a sources.toml, checked; ConfigError says what is wrong and where."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"can't read the sources in {path}: {exc}") from exc
    raw_sources = data.get("source")
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        raise ConfigError(f"{path.name}: 'source' must be a list of [[source]] tables")
    out: list[Source] = []
    for i, s in enumerate(raw_sources):
        at = f"{path.name}: source {i + 1}"
        if not isinstance(s, dict):
            raise ConfigError(f"{at} must be a table")
        name = " ".join(str(s.get("name") or "").split())
        if not name:
            raise ConfigError(f"{at} has no name")
        at = f"{path.name}: {name}"
        access = s.get("access", "free")
        if access not in ACCESS:
            raise ConfigError(f"{at}: access must be free or paywalled, got {access!r}")
        feeds = s.get("feeds")
        if not isinstance(feeds, dict) or not feeds:
            raise ConfigError(f"{at} has no feeds: add [source.feeds] with section = \"https://...\"")
        parsed_feeds: list[tuple[str, str]] = []
        for k, v in feeds.items():
            if not isinstance(k, str) or not k.strip():
                raise ConfigError(f"{at}: feed section name must not be empty")
            sec = k.strip()
            parsed_feeds.append((sec, _https(v, f"{at}: feed {sec}")))
        unlocked = _https(s["unlocked"], f"{at}: unlocked") if s.get("unlocked") else ""
        if unlocked and access != "paywalled":
            raise ConfigError(f"{at}: unlocked is only for a paywalled source")
        if any(x.name.lower() == name.lower() for x in out):
            raise ConfigError(f"{at} is listed twice")
        out.append(Source(
            name=name,
            feeds=tuple(parsed_feeds),
            access=access,
            unlocked=unlocked,
            unlocked_label=" ".join(str(s.get("unlocked_label") or "").split()) or (f"{name}, unlocked" if unlocked else ""),
        ))
    if not out:
        raise ConfigError(f"{path} lists no sources")
    return tuple(out)


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    get = lambda key, default="": (env.get(key) or default).strip()  # noqa: E731 - an empty value counts as unset

    raw_ntfy = env.get("NTFY_URL") or ""
    if raw_ntfy and _has_ctrl(raw_ntfy):
        raise ConfigError("NTFY_URL must be an http(s) URL without control characters")
    ntfy_url = raw_ntfy.strip()
    if ntfy_url:
        if any(ch.isspace() for ch in ntfy_url):
            raise ConfigError("NTFY_URL must be an http(s) URL without whitespace")
        parts = _urlsplit_safe(ntfy_url, "NTFY_URL must be an http(s) URL (https://host/<topic>)")
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
            raise ConfigError("NTFY_URL must be an http(s) URL (https://host/<topic>)")
        if not parts.path.strip("/"):
            raise ConfigError("NTFY_URL must name a topic: https://ntfy.sh/<topic>")

    raw_ntfy_token = env.get("NTFY_TOKEN") or ""
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw_ntfy_token):
        raise ConfigError("NTFY_TOKEN must contain only printable ASCII characters without control characters")
    ntfy_token = raw_ntfy_token.strip()
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in ntfy_token):
        raise ConfigError("NTFY_TOKEN must not contain whitespace or control characters")

    raw_brief_url = env.get("BRIEF_URL") or ""
    if raw_brief_url and _has_ctrl(raw_brief_url):
        raise ConfigError("BRIEF_URL must not contain control characters")
    brief_url = raw_brief_url.strip()
    if brief_url:
        if any(ch.isspace() for ch in brief_url):
            raise ConfigError("BRIEF_URL must not contain whitespace")
        parts = _urlsplit_safe(brief_url, f"BRIEF_URL must be an http(s) URL, got {brief_url!r}")
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
            raise ConfigError(f"BRIEF_URL must be an http(s) URL, got {brief_url!r}")
        brief_url = brief_url.rstrip("/")

    raw_tts_url = env.get("TTS_URL") or ""
    if raw_tts_url and _has_ctrl(raw_tts_url):
        raise ConfigError("TTS_URL must not contain control characters")
    tts_url = raw_tts_url.strip()
    if tts_url:
        if any(ch.isspace() for ch in tts_url):
            raise ConfigError("TTS_URL must not contain whitespace")
        parts = _urlsplit_safe(tts_url, f"TTS_URL must be an http(s) URL, got {tts_url!r}")
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
            raise ConfigError(f"TTS_URL must be an http(s) URL, got {tts_url!r}")

    raw_tts_voice = env.get("TTS_VOICE")
    if raw_tts_voice:
        if _has_ctrl(raw_tts_voice):
            raise ConfigError("TTS_VOICE must not contain control characters")
        tts_voice = raw_tts_voice.strip()
        if not tts_voice:
            raise ConfigError("TTS_VOICE must not be empty")
    else:
        tts_voice = "alloy"

    raw_host = env.get("HOST")
    if raw_host:
        if _has_ctrl(raw_host):
            raise ConfigError("HOST must not contain control characters")
        host = raw_host.strip()
        if not host or any(ch.isspace() for ch in host):
            raise ConfigError("HOST must be non-empty without whitespace or control characters")
    else:
        host = "0.0.0.0"

    tts_format = get("TTS_FORMAT", "mp3").lower()
    if tts_format not in {"mp3", "wav", "ogg"}:
        raise ConfigError(f"TTS_FORMAT must be mp3, wav or ogg, got {tts_format!r}")
    effort = get("ANTHROPIC_EFFORT", "medium").lower()
    if effort not in {"low", "medium", "high", "xhigh", "max"}:
        raise ConfigError(f"ANTHROPIC_EFFORT must be low, medium, high, xhigh or max, got {effort!r}")
    mode = get("BRIEF_MODE", "internal").lower()
    if mode not in {"internal", "external"}:
        raise ConfigError(f"BRIEF_MODE must be internal or external, got {mode!r}")
    try:
        max_window_hours = int(get("MAX_WINDOW_HOURS", "72"))
    except ValueError as exc:
        raise ConfigError("MAX_WINDOW_HOURS must be a number") from exc
    if not 1 <= max_window_hours <= 336:
        raise ConfigError(f"MAX_WINDOW_HOURS must be between 1 and 336, got {max_window_hours}")
    try:
        port = int(get("PORT", "4960"))
    except ValueError as exc:
        raise ConfigError("PORT must be a number") from exc
    if not 0 <= port <= 65535:
        raise ConfigError(f"PORT must be between 0 and 65535, got {port}")
    tz_name = get("TZ", "Europe/Amsterdam")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"TZ is not a known time zone: {tz_name!r}") from exc

    return Config(
        tz=tz,
        run_at=_time(get("BRIEF_TIME", "07:00")),
        data_dir=Path(get("DATA_DIR", "./data")),
        sources=load_sources(Path(get("SOURCES_FILE")) if get("SOURCES_FILE") else DEFAULT_SOURCES),
        anthropic_key=get("ANTHROPIC_API_KEY"),
        anthropic_model=get("ANTHROPIC_MODEL", "claude-opus-5-5"),
        anthropic_effort=effort,
        gemini_key=get("GEMINI_API_KEY"),
        gemini_model=get("GEMINI_MODEL", "gemini-3.7-flash"),
        openai_key=get("OPENAI_API_KEY"),
        openai_model=get("OPENAI_MODEL", "gpt-5.4-mini"),
        ntfy_url=ntfy_url,
        ntfy_token=ntfy_token,
        brief_url=brief_url,
        host=host,
        port=port,
        tweaks=get("BRIEF_TWEAKS").lower() in {"1", "true", "yes"},
        mode=mode,
        max_window_hours=max_window_hours,
        tts_url=tts_url,
        tts_voice=tts_voice,
        tts_format=tts_format,
        tts_api_key=get("TTS_API_KEY"),
        tts_model=get("TTS_MODEL", "tts-1"),
        tts_auto=get("TTS_AUTO").lower() in {"1", "true", "yes"},
    )
