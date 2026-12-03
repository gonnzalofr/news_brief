"""Runs the job once a day at BRIEF_TIME, in the configured time zone."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# Started late (a restart, a reboot): still write today's brief if it's this soon after the time.
CATCH_UP = timedelta(hours=4)
# When a run fails (e.g. every feed down) and today's brief is still missing, try again shortly.
RETRY_DELAY = timedelta(minutes=15)
MAX_RETRIES = 3


def next_run(now: datetime, at: time, tz: ZoneInfo) -> datetime:
    """The next local `at` strictly after `now`. Built from the local date, so DST is handled."""
    local = now.astimezone(tz)
    candidate = datetime.combine(local.date(), at, tzinfo=tz)
    if candidate <= local:
        candidate = datetime.combine(local.date() + timedelta(days=1), at, tzinfo=tz)
    return candidate


def due_now(now: datetime, at: time, tz: ZoneInfo, has_today: bool) -> bool:
    """True when today's time has passed, within CATCH_UP, and there is no brief for today yet."""
    local = now.astimezone(tz)
    today_at = datetime.combine(local.date(), at, tzinfo=tz)
    return not has_today and today_at <= local < today_at + CATCH_UP


def _wait_until(target: datetime, tz: ZoneInfo, stop: threading.Event, now_fn: Callable[[ZoneInfo], datetime]) -> None:
    """Short waits, so a changed clock (suspend, NTP) can't push the run far off."""
    while not stop.is_set():
        remaining = (target - now_fn(tz)).total_seconds()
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
        retry_at = current + retry_delay
        if retry_at >= next_run(current, at, tz):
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
    if not stop.is_set() and due_now(now_fn(tz), at, tz, has_today()):
        log.info("today's brief is late; writing it now")
        _run_with_retries(at, tz, job, has_today, stop, retry_delay, max_retries, now_fn)
    while not stop.is_set():
        target = next_run(now_fn(tz), at, tz)
        log.info("next brief at %s", target.isoformat(timespec="minutes"))
        _wait_until(target, tz, stop, now_fn)
        if not stop.is_set():
            _run_with_retries(at, tz, job, has_today, stop, retry_delay, max_retries, now_fn)


def _safe(job: Callable[[], object]) -> bool:
    try:
        job()
        return True
    except Exception:  # one bad morning must not stop tomorrow's
        log.exception("the brief failed")
        return False
