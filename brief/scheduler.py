"""Runs the job once a day at BRIEF_TIME, in the configured time zone."""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# Started late (a restart, a reboot): still write today's brief if it's this soon after the time.
CATCH_UP = timedelta(hours=4)
# When a run fails (e.g. every feed down) and today's brief is still missing, try again shortly.
RETRY_DELAY = timedelta(minutes=15)
MAX_RETRIES = 3
# Backoff when an unexpected error happens in the outer scheduler loop.
LOOP_ERROR_BACKOFF = 60.0


def _resolve_local(day: date, at: time, tz: ZoneInfo) -> datetime:
    """Resolves a local (date, time) in `tz` cleanly across DST transitions.

    Ambiguous fall-back wall times pick the first occurrence (fold=0). Non-existent
    spring-forward wall times advance to the exact post-transition local instant so the
    returned datetime always round-trips cleanly through UTC.
    """
    dt0 = datetime.combine(day, at, tzinfo=tz).replace(fold=0)
    rt0 = dt0.astimezone(timezone.utc).astimezone(tz)
    if rt0.replace(tzinfo=None) != dt0.replace(tzinfo=None):
        return rt0
    return dt0


def next_run(now: datetime, at: time, tz: ZoneInfo) -> datetime:
    """The next local `at` strictly after `now` (compared in UTC so DST folds never double-run)."""
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    candidate = _resolve_local(local.date(), at, tz)
    if candidate.astimezone(timezone.utc) <= now_utc:
        candidate = _resolve_local(local.date() + timedelta(days=1), at, tz)
    return candidate


def due_now(now: datetime, at: time, tz: ZoneInfo, has_today: bool) -> bool:
    """True when today's time has passed, within CATCH_UP (in real UTC elapsed time), and no brief exists yet."""
    if has_today:
        return False
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    today_utc = _resolve_local(local.date(), at, tz).astimezone(timezone.utc)
    return today_utc <= now_utc < today_utc + CATCH_UP


def _wait_until(target: datetime, tz: ZoneInfo, stop: threading.Event, now_fn: Callable[[ZoneInfo], datetime]) -> None:
    """Short waits in UTC, so a changed clock (suspend, NTP, DST) can't push the run far off."""
    target_utc = target.astimezone(timezone.utc)
    while not stop.is_set():
        remaining = (target_utc - now_fn(tz).astimezone(timezone.utc)).total_seconds()
        if remaining <= 0:
            return
        stop.wait(min(60.0, remaining))


def _run_with_retries(
    at: time,
    tz: ZoneInfo,
    job: Callable[[], object],
    has_today: Callable[[], bool],
    stop: threading.Event,
    retry_delay: timedelta = RETRY_DELAY,
    max_retries: int = MAX_RETRIES,
    now_fn: Callable[[ZoneInfo], datetime] = datetime.now,
) -> bool:
    """Runs `job`; if it fails and today's brief is still missing, retries up to `max_retries` times."""
    if _safe(job) or has_today():
        return True
    for attempt in range(1, max_retries + 1):
        if stop.is_set() or has_today():
            return has_today()
        current = now_fn(tz)
        retry_utc = current.astimezone(timezone.utc) + retry_delay
        retry_at = retry_utc.astimezone(tz)
        if retry_utc >= next_run(current, at, tz).astimezone(timezone.utc):
            break
        log.warning("today's brief is still missing; retry %d/%d at %s", attempt, max_retries, retry_at.isoformat(timespec="minutes"))
        _wait_until(retry_at, tz, stop, now_fn)
        if stop.is_set() or has_today():
            return has_today()
        if _safe(job) or has_today():
            log.info("retry %d/%d wrote today's brief", attempt, max_retries)
            return True
    if not stop.is_set() and not has_today():
        log.error("today's brief still missing after %d retries; waiting for tomorrow", max_retries)
    return False


def loop(
    at: time,
    tz: ZoneInfo,
    job: Callable[[], object],
    has_today: Callable[[], bool],
    stop: threading.Event,
    *,
    retry_delay: timedelta = RETRY_DELAY,
    max_retries: int = MAX_RETRIES,
    now_fn: Callable[[ZoneInfo], datetime] = datetime.now,
) -> None:
    while not stop.is_set():
        try:
            if due_now(now_fn(tz), at, tz, has_today()):
                log.info("today's brief is late; writing it now")
                _run_with_retries(at, tz, job, has_today, stop, retry_delay, max_retries, now_fn)
            break
        except Exception:
            log.exception("scheduler catch-up check failed; retrying in %.0fs", LOOP_ERROR_BACKOFF)
            stop.wait(LOOP_ERROR_BACKOFF)
    while not stop.is_set():
        try:
            target = next_run(now_fn(tz), at, tz)
            log.info("next brief at %s", target.isoformat(timespec="minutes"))
            _wait_until(target, tz, stop, now_fn)
            if not stop.is_set() and not has_today():
                _run_with_retries(at, tz, job, has_today, stop, retry_delay, max_retries, now_fn)
        except Exception:
            log.exception("scheduler loop failed; retrying in %.0fs", LOOP_ERROR_BACKOFF)
            stop.wait(LOOP_ERROR_BACKOFF)


def _safe(job: Callable[[], object]) -> bool:
    try:
        job()
        return True
    except Exception:  # one bad morning must not stop tomorrow's
        log.exception("the brief failed")
        return False
