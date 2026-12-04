"""The brief written by an agent outside this process, instead of a model API.

`fetch` reads the feeds, keeps the items in DATA_DIR/pending.json and hands the agent the
items with the editor's instructions and the schema from prompt.py. `ingest` checks the
agent's answer against exactly those items, with model.py's rules, and publishes it like a
model-written brief: saved, recorded in state.json (so /readyz sees it), pushed.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import uuid
from datetime import datetime
from typing import Callable

from . import feeds, job, notify, prompt
from .config import Config
from .feeds import Article
from .model import Brief, from_model, iso, problems, without_model
from .store import Store, file_lock

log = logging.getLogger(__name__)

PENDING_VERSION = 2  # 2: items carry source and access (0.3.0)
DEFAULT_WRITER = "an external agent"
_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t]*\r?\n(.*)\r?\n```$", re.DOTALL)


class NoPending(RuntimeError):
    """There is no pending.json to check an answer against."""


class Invalid(ValueError):
    """The answer doesn't hold up; `problems` says how, one line each. Nothing was saved."""

    def __init__(self, found: list[str]):
        super().__init__(f"{len(found)} problem{'s' if len(found) != 1 else ''}")
        self.problems = found


def fetch(
    cfg: Config, store: Store, now: datetime | None = None, push: bool = True,
    fetch: Callable | None = None, send: Callable | None = None, skip_if_today: bool = False,
) -> dict:
    """Reads the feeds, saves pending.json, and returns what the agent needs to write the brief.

    With `skip_if_today`, returns `{"skipped": True, "date": ...}` without reading feeds or
    touching pending.json when today's brief already exists. Raises job.NoFeeds (pushed, unless
    push is False) when every feed failed.
    """
    now = (now or datetime.now(cfg.tz)).astimezone(cfg.tz)
    day = now.date()
    if skip_if_today and store.load(day.isoformat()) is not None:
        log.info("brief for %s already exists; skipping fetch", day.isoformat())
        return {"skipped": True, "date": day.isoformat()}
    start, end, candidates, feed_errors, unlocked = job.collect(cfg, store, now, push, fetch or feeds.fetch, send or notify.send)
    fetch_id = uuid.uuid4().hex[:12]
    brief = {
        "date": day.isoformat(),
        "fetch_id": fetch_id,
        "fetched": iso(now),
        "window_start": iso(start),
        "window_end": iso(end),
        "timezone": cfg.tz.key,
        "weekend": day.weekday() >= 5,
        "candidates": len(candidates),
        "feed_errors": feed_errors,
        "unlocked": unlocked,  # every id the reader's subscription opens now (FT Edit), recorded when the brief goes out
    }
    items = [a.to_dict() for a in candidates]
    store.save_pending({"version": PENDING_VERSION, "fetch_id": fetch_id, "brief": brief, "items": items})
    log.info("%d items for %s kept in %s (fetch_id=%s)", len(items), brief["date"], store.pending_path, fetch_id)
    has_readable = any(a.readable for a in candidates)
    if has_readable:
        how = prompt.AGENT
    elif candidates:
        how = (
            "No readable items were published in this window. Run `python -m brief ingest --fallback` to send "
            "the brief that says so."
        )
    else:
        how = (
            "No outlet published anything in this window. Run `python -m brief ingest --fallback` to send "
            "the brief that says so."
        )
    return {
        "fetch_id": fetch_id,
        "brief": brief,
        "instructions": {
            "how": how,
            "context": prompt.window_note(candidates, cfg.tz, start, end) + ".",
            "system": prompt.SYSTEM,
            "schema": prompt.SCHEMA,
        },
        "items": items,
        "pending": str(store.pending_path),
    }


def parse(text: str | None) -> object:
    """The agent's JSON. A Markdown code fence around it is allowed."""
    text = (text or "").strip()
    if match := _FENCE.match(text):
        text = match.group(1).strip()
    if not text:
        raise Invalid(["the answer is empty: send one JSON object with stories, lines and reads"])
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise Invalid([f"the answer is not valid JSON: {exc.msg} at line {exc.lineno}, column {exc.colno}"]) from exc


def load_pending(store: Store) -> tuple[dict, list[Article]]:
    pending = store.load_pending()
    if pending is None:
        raise NoPending(f"No pending brief at {store.pending_path}: run `python -m brief fetch` first.")
    if pending.get("version") != PENDING_VERSION:
        raise NoPending(f"{store.pending_path} is from another version of news_brief: run `python -m brief fetch` again.")
    try:
        raw_brief = pending["brief"]
        raw_items = pending["items"]
        if not isinstance(raw_brief, dict) or not isinstance(raw_items, list):
            raise TypeError("pending.json has invalid brief or items field")
        meta = dict(raw_brief)
        for required in ("date", "window_start", "window_end"):
            val = meta.get(required)
            if not isinstance(val, str) or not val.strip():
                raise KeyError(f"missing or invalid {required!r} in pending.json brief metadata")
        if "fetch_id" not in meta and "fetch_id" in pending:
            meta["fetch_id"] = pending["fetch_id"]
        items = [Article.from_dict(d) for d in raw_items]
    except (KeyError, TypeError, ValueError) as exc:
        raise NoPending(f"{store.pending_path} is malformed ({exc}): run `python -m brief fetch` again.") from exc
    return meta, items


def _clear_pending_if_matching(store: Store, expected_fetch_id: str) -> None:
    """Clears pending.json only when on-disk fetch_id still matches expected_fetch_id."""
    params = inspect.signature(store.clear_pending).parameters
    if "fetch_id" in params:
        store.clear_pending(fetch_id=expected_fetch_id)  # type: ignore[call-arg]
        return
    if "expected_fetch_id" in params:
        store.clear_pending(expected_fetch_id=expected_fetch_id)  # type: ignore[call-arg]
        return
    with file_lock(store.root / ".pending.lock"):
        try:
            raw = json.loads(store.pending_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            store.pending_path.unlink(missing_ok=True)
            return
        if not isinstance(raw, dict):
            store.pending_path.unlink(missing_ok=True)
            return
        disk_fid = raw.get("fetch_id") or (raw.get("brief") if isinstance(raw.get("brief"), dict) else {}).get("fetch_id") or ""
        if not expected_fetch_id or disk_fid == expected_fetch_id:
            store.pending_path.unlink(missing_ok=True)


def check_fetch_id(meta: dict, fetch_id: str) -> None:
    """Rejects a stale ingest when another fetch has overwritten pending.json."""
    if not fetch_id:
        return
    actual = meta.get("fetch_id") or ""
    if fetch_id != actual:
        raise Invalid([
            f"fetch_id mismatch: expected {fetch_id!r}, pending.json has {actual or '(none)'!r} "
            "(another fetch may have overwritten it)"
        ])


def ingest(
    cfg: Config, store: Store, text: str | None, writer: str = "", day: str = "", fallback: bool = False,
    push: bool = True, now: datetime | None = None, send: Callable | None = None,
    fetch_id: str = "", dry_run: bool = False,
    *, on_published: Callable[[Brief], None] | None = None,
) -> tuple[Brief, bool]:
    """Checks the answer against pending.json and publishes the brief; then pending.json goes.

    The brief and whether the push went out. Raises NoPending, or Invalid with every problem
    found, in which case nothing is saved and pending.json stays for the next try. With
    `fallback`, or when the window held no readable items, `text` is not read: the outlets' own
    headlines go out. With `dry_run`, full validation runs and the brief is returned without
    saving, updating state, clearing pending.json, or pushing.
    """
    with file_lock(store.root / ".ingest.lock"):
        meta, candidates = load_pending(store)
        check_fetch_id(meta, fetch_id)
        now = (now or datetime.now(cfg.tz)).astimezone(cfg.tz)
        failures = [f"feed {x}" for x in meta.get("feed_errors", [])]

        has_readable = any(a.readable for a in candidates)
        if fallback or not has_readable:
            stories, lines, reads, writer = without_model(candidates), [], [], ""
            if fallback and has_readable:
                failures.insert(0, "the agent sent no brief (ingest --fallback)")
        else:
            data = parse(text)
            found = problems(data, candidates)
            if found:
                raise Invalid(found)
            stories, lines, reads = from_model(data, candidates)
            writer = " ".join(writer.split())[:80] or DEFAULT_WRITER

        brief = Brief(
            date=day or meta["date"],
            issued=iso(now),
            window_start=meta["window_start"],
            window_end=meta["window_end"],
            candidates=len(candidates),
            stories=stories,
            lines=lines,
            reads=reads,
            writer=writer,
            failures=failures,
        )
        if dry_run:
            log.info("dry-run %s: %d stories by %s (nothing saved)", brief.date, len(brief.stories), brief.writer or "no model")
            return brief, False
        pending_fid = str(meta.get("fetch_id") or "")
        pushed = job.publish(
            cfg, store, brief, push, send or notify.send, meta.get("unlocked"),
            now=now,
            before_push=lambda: _clear_pending_if_matching(store, pending_fid),
            on_published=on_published,
        )
        log.info("%s: %d stories by %s", brief.date, len(brief.stories), brief.writer or "no model")
        return brief, pushed
