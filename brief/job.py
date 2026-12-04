"""One morning's run: read the feeds, have a model write the brief, save it, push it."""

from __future__ import annotations

import inspect
import logging
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import urlsplit

from . import audio, feeds, llm, notify, prompt
from .config import Config
from .model import Brief, from_model, iso, without_model
from .store import Store

log = logging.getLogger(__name__)


class NoFeeds(RuntimeError):
    """Every feed failed: there is nothing to write a brief from."""


def _cfg_secrets(cfg: Config) -> tuple[str, ...]:
    out: list[str] = [
        cfg.anthropic_key,
        cfg.gemini_key,
        cfg.openai_key,
        cfg.ntfy_token,
        cfg.tts_api_key,
    ]
    if cfg.ntfy_url:
        out.append(cfg.ntfy_url)
        stripped = cfg.ntfy_url.rstrip("/")
        if stripped != cfg.ntfy_url:
            out.append(stripped)
        try:
            path = urlsplit(cfg.ntfy_url).path.rstrip("/")
        except ValueError:
            path = ""
        if path:
            topic = path.rsplit("/", 1)[-1]
            if topic:
                out.append(f"/{topic}")
                if len(topic) >= 4:
                    out.append(topic)
    return tuple(s for s in out if s)


def _accepts_cache_path(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "cache_path" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _unlocked_feed_errored(cfg: Config, failures: list[str]) -> bool:
    feed_lines = [f.lower() for f in failures if f.lower().startswith("feed ")]
    if not feed_lines:
        return False
    for s in cfg.sources:
        if not s.unlocked or not s.unlocked_label:
            continue
        prefix = f"feed {s.name} {s.unlocked_label}:".lower()
        if any(line.startswith(prefix) for line in feed_lines):
            return True
    return False


def window(store: Store, cfg: Config, now: datetime) -> tuple[datetime, datetime]:
    """From where the previous day's brief stopped to now; 24 hours for the first one, at most 72."""
    today = now.astimezone(cfg.tz).date().isoformat()
    earliest = now - timedelta(hours=cfg.max_window_hours)
    prev = store.latest_before(today)
    start = datetime.fromisoformat(prev.window_end) if prev else now - timedelta(hours=24)
    return min(max(start, earliest), now), now


def collect(
    cfg: Config, store: Store, now: datetime, push: bool = True, fetch: Callable | None = None, send: Callable = notify.send
) -> tuple[datetime, datetime, list[feeds.Article], list[str], list[str]]:
    """The window, the articles for the brief, the feeds that failed and the ids now unlocked.

    The articles are those published in the window, and every unlocked one (FT Edit) that wasn't
    unlocked at the last brief: a day's FT Edit picks are often published before the window
    opens, and they are the FT pieces the reader can open. Raises NoFeeds, pushed, when all failed.
    """
    store.set_state(last_attempt=iso(now))
    start, end = window(store, cfg, now)
    fetch_fn = feeds.fetch if fetch is None else fetch
    if fetch_fn is feeds.fetch and _accepts_cache_path(fetch_fn):
        articles, feed_errors = fetch_fn(cfg.sources, cache_path=store.root / "feed-cache.json")
    else:
        articles, feed_errors = fetch_fn(cfg.sources)
    if not articles:
        scrubbed_errors = llm.scrub_secrets("; ".join(feed_errors), _cfg_secrets(cfg))
        msg = "Every feed failed: " + scrubbed_errors[:500]
        store.set_state(last_error=msg)
        if push:
            send(cfg.ntfy_url, cfg.ntfy_token, "Morning brief failed", msg, priority=4, tags=["warning"])
        raise NoFeeds(msg)
    candidates = feeds.in_window(articles, start, end)
    unlocked = [a for a in articles if a.access == feeds.UNLOCKED]
    seen = set(store.state().get("unlocked_seen") or [])
    earliest = now - timedelta(hours=cfg.max_window_hours)
    new = [a for a in unlocked if a.id not in seen and earliest < a.published <= start]
    candidates = sorted(candidates + new, key=lambda a: a.published, reverse=True)
    log.info("%d articles from %d sources, %d in the window, %d more newly unlocked", len(articles), len(cfg.sources),
             len(candidates) - len(new), len(new))
    return start, end, candidates, feed_errors, sorted(a.id for a in unlocked)


def publish(
    cfg: Config,
    store: Store,
    brief: Brief,
    push: bool = True,
    send: Callable = notify.send,
    unlocked: list[str] | None = None,
    *,
    now: datetime | None = None,
    before_push: Callable[[], None] | None = None,
    on_published: Callable[[Brief], None] | None = None,
) -> bool:
    """Saves the brief, records the success (and the ids unlocked when it was fetched), and pushes it.

    True when the push went out.
    """
    secrets = _cfg_secrets(cfg)
    brief.failures = [llm.scrub_secrets(f, secrets) for f in brief.failures]
    store.save(brief)

    if now is not None:
        ref_day = now.astimezone(cfg.tz).date().isoformat()
    else:
        try:
            ref_day = datetime.fromisoformat(brief.issued).astimezone(cfg.tz).date().isoformat()
        except ValueError:
            ref_day = datetime.now(cfg.tz).date().isoformat()
    is_backfill = brief.date < ref_day

    if not is_backfill:
        seen: dict[str, object] = {}
        if unlocked is not None:
            errored = _unlocked_feed_errored(cfg, brief.failures)
            if errored:
                existing = list(store.state().get("unlocked_seen") or [])
                if unlocked:
                    seen["unlocked_seen"] = sorted(set(existing) | set(unlocked))
            else:
                seen["unlocked_seen"] = unlocked
        store.set_state(last_success=brief.issued, last_error="", last_writer=brief.writer, **seen)

    if before_push is not None:
        before_push()

    pushed = _push(cfg, brief, send) if push else False

    if on_published is not None:
        try:
            on_published(brief)
        except Exception as exc:
            detail = llm.scrub_secrets(str(exc), _cfg_secrets(cfg))
            log.error("on_published hook failed for %s: %s: %s", brief.date, type(exc).__name__, detail)

    if cfg.tts_auto and cfg.tts_url and brief.stories:
        try:
            audio.generate_audio(brief, cfg)
        except Exception as exc:
            tts_secrets = list(_cfg_secrets(cfg))
            if cfg.tts_url:
                try:
                    parts = urlsplit(cfg.tts_url)
                    if parts.password:
                        tts_secrets.append(parts.password)
                    if parts.username:
                        tts_secrets.append(parts.username)
                except ValueError:
                    pass
            detail = llm.scrub_secrets(str(exc), tts_secrets)
            log.error("Automatic audio synthesis failed for %s: %s: %s", brief.date, type(exc).__name__, detail)

    return pushed


def run(
    cfg: Config,
    store: Store,
    now: datetime | None = None,
    push: bool = True,
    fetch: Callable | None = None,
    chain: list | None = None,
    send: Callable = notify.send,
    *,
    on_published: Callable[[Brief], None] | None = None,
) -> Brief:
    now = (now or datetime.now(cfg.tz)).astimezone(cfg.tz)
    start, end, candidates, feed_errors, unlocked = collect(cfg, store, now, push, fetch, send)

    secrets = _cfg_secrets(cfg)
    stories, lines, reads, writer, failures = [], [], [], "", []
    if any(a.readable for a in candidates):
        outcome = llm.write(
            chain if chain is not None else llm.providers(cfg),
            prompt.SYSTEM,
            prompt.user_message(candidates, cfg.tz, start, end),
            prompt.SCHEMA,
            check=lambda data: from_model(data, candidates),
            secrets=secrets,
        )
        failures = outcome.failures
        if outcome.value:
            stories, lines, reads = outcome.value
            writer = outcome.writer
        else:
            stories = without_model(candidates)

    all_failures = [llm.scrub_secrets(f, secrets) for f in failures + [f"feed {x}" for x in feed_errors]]
    brief = Brief(
        date=now.date().isoformat(),
        issued=iso(now),
        window_start=iso(start),
        window_end=iso(end),
        candidates=len(candidates),
        stories=stories,
        lines=lines,
        reads=reads,
        writer=writer,
        failures=all_failures,
    )
    publish(cfg, store, brief, push, send, unlocked, now=now, on_published=on_published)
    return brief


def _push(cfg: Config, brief: Brief, send: Callable) -> bool:
    day = datetime.fromisoformat(brief.issued)
    title = f"Morning brief · {day.strftime('%a %d %b')}"
    if not brief.stories:
        lines = ["Nothing new since the last brief."]
    else:
        lines = [f"• {s.headline}" for s in brief.stories[:3]]
        if len(brief.stories) > 3:
            lines.append(f"and {len(brief.stories) - 3} more")
    if brief.stories and not brief.writer:
        lines.append("No model could write it today: these are the outlets' own headlines.")
    click = f"{cfg.brief_url}/{brief.date}" if cfg.brief_url else ""
    return send(cfg.ntfy_url, cfg.ntfy_token, title, "\n".join(lines), click=click,
         priority=3 if brief.writer or not brief.stories else 4, tags=["newspaper"])
