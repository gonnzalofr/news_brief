"""The push to the phone, through ntfy, like the homelab's other services."""

from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SEND_RETRIES = 3
RETRY_BASE_DELAY = 0.5
_TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})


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
    parts = urlsplit(ntfy_url.strip())
    topic = parts.path.strip("/")
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname or not topic:
        log.warning("invalid NTFY_URL; not sending %r", title)
        return False
    body = {"topic": topic, "title": title, "message": message, "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{parts.scheme}://{parts.netloc}/", data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - the operator's own ntfy server
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if attempt < retries and code in _TRANSIENT_HTTP:
                delay = backoff * (2 ** attempt)
                log.warning("ntfy push returned %d; retrying in %.1fs (%d/%d)", code, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            log.warning("ntfy push failed: HTTP %d", code)
            return False
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
            if attempt < retries:
                delay = backoff * (2 ** attempt)
                log.warning("ntfy push failed (%s); retrying in %.1fs (%d/%d)", exc, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            log.warning("ntfy push failed: %s", exc)
            return False
        except Exception as exc:  # a failed push must never fail the brief
            log.warning("ntfy push failed: %s", exc)
            return False
    return False
