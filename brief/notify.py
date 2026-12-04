"""The push to the phone, through ntfy, like the homelab's other services."""

from __future__ import annotations

import http.client
import json
import logging
import random
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SEND_RETRIES = 3
RETRY_BASE_DELAY = 0.5
MAX_RETRY_AFTER = 60.0
_TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})
_NON_RETRYABLE: tuple[type[BaseException], ...] = (
    http.client.InvalidURL,
    ValueError,
    *((getattr(http.client, "InvalidHeader"),) if hasattr(http.client, "InvalidHeader") else ()),
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Blocks redirects so 301/302/303 never downgrades POST to GET or leaks Authorization."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect blocked ({msg})", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _valid_token(token: str) -> bool:
    return not any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in token)


def _scrub(text: str, *, token: str = "", url: str = "", topic: str = "") -> str:
    out = text
    secrets = [s for s in (url, token, f"/{topic}" if topic else "", topic) if s]
    for secret in sorted(set(secrets), key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    return out


def _retry_after(headers) -> float | None:
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    raw = raw.strip()
    try:
        delay = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delay = (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, IndexError):
            return None
    if delay < 0:
        return 0.0
    return min(delay, MAX_RETRY_AFTER)


def send(
    ntfy_url: str,
    token: str,
    title: str,
    message: str,
    click: str = "",
    priority: int = 3,
    tags: list[str] | None = None,
    *,
    retries: int = SEND_RETRIES,
    backoff: float = RETRY_BASE_DELAY,
) -> bool:
    """Publishes as JSON, so the title and message may hold any character. False when it failed."""
    if not ntfy_url:
        log.info("no NTFY_URL set; not sending %r", title)
        return False
    cleaned_url = ntfy_url.strip()
    try:
        parts = urlsplit(cleaned_url)
    except ValueError:
        log.warning("invalid NTFY_URL; not sending %r", title)
        return False
    stripped_path = parts.path.rstrip("/")
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname or not stripped_path:
        log.warning("invalid NTFY_URL; not sending %r", title)
        return False
    prefix, topic = stripped_path.rsplit("/", 1) if "/" in stripped_path else ("", stripped_path)
    if not topic:
        log.warning("invalid NTFY_URL; not sending %r", title)
        return False
    if token and not _valid_token(token):
        log.warning("invalid NTFY_TOKEN; not sending %r", title)
        return False
    body = {"topic": topic, "title": title, "message": message, "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    post_url = f"{parts.scheme}://{parts.netloc}{prefix}/"
    req = urllib.request.Request(
        post_url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for attempt in range(retries + 1):
        try:
            with opener.open(req, timeout=20) as resp:  # noqa: S310 - the operator's own ntfy server
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            code = exc.code
            ra = _retry_after(exc.headers) if code == 429 else None
            try:
                exc.close()
            except Exception:
                pass
            if attempt < retries and code in _TRANSIENT_HTTP:
                delay = ra if ra is not None else backoff * (2 ** attempt) + random.uniform(0, backoff)
                log.warning("ntfy push returned %d; retrying in %.1fs (%d/%d)", code, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            log.warning("ntfy push failed: HTTP %d", code)
            return False
        except _NON_RETRYABLE as exc:
            detail = _scrub(str(exc), token=token, url=cleaned_url, topic=topic)
            log.warning("ntfy push failed (invalid request): %s", detail)
            return False
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
            detail = _scrub(str(exc), token=token, url=cleaned_url, topic=topic)
            if attempt < retries:
                delay = backoff * (2 ** attempt) + random.uniform(0, backoff)
                log.warning("ntfy push failed (%s); retrying in %.1fs (%d/%d)", detail, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            log.warning("ntfy push failed: %s", detail)
            return False
        except Exception as exc:  # a failed push must never fail the brief
            detail = _scrub(str(exc), token=token, url=cleaned_url, topic=topic)
            log.warning("ntfy push failed: %s", detail)
            return False
    return False
