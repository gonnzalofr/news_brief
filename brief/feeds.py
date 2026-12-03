"""Reading the outlets' public feeds (brief/sources.toml): headline, standfirst, link and time.

Nothing here logs in anywhere. The feeds are public; the articles themselves are not read.
A paywalled outlet can name an `unlocked` feed (the FT's FT Edit): its items are marked as
readable, and the outlet's other items as paywalled.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import io
import ipaddress
import json
import logging
import os
import random
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .config import Source

log = logging.getLogger(__name__)


def _version() -> str:
    try:
        v = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        return v or "0.0"
    except OSError:
        return "0.0"


USER_AGENT = f"news-brief/{_version()} (personal RSS reader)"
MAX_FEED_BYTES = 5 * 1024 * 1024  # 5 MiB wire and decompressed cap for the 256m container
MAX_PER_HOST = 2
FETCH_RETRIES = 2
RETRY_BASE_DELAY = 0.5
_TRANSIENT_HTTP = frozenset({429, 500, 502, 503, 504})
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598 / Tailscale
_UUID = re.compile(r"/content/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_TAG = re.compile(r"<(?:![^>]*|\?[^>]*|/?[a-zA-Z][^>]*)>")
_ATOM = "{http://www.w3.org/2005/Atom}"
_DC = "{http://purl.org/dc/elements/1.1/}"

# Tracking query parameters stripped from non-FT links while keeping CMS IDs (?p=123, ?id=456).
_TRACKING_PREFIXES = ("utm_", "syn-", "at_", "mc_", "wt_", "guce_")
_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "twclid", "igshid",
    "ocid", "ref", "ref_src", "ref_url", "ncid", "cmp", "cmpid", "icid", "s_cid",
    "maca", "__source", "guccounter", "_hsenc", "_hsmi", "mkt_tok",
})

# How an item opens: in full for anyone, through the reader's subscription, or not at all.
FREE, UNLOCKED, PAYWALLED = "free", "unlocked", "paywalled"


class SSRFError(ValueError):
    """A feed URL or redirect resolved to a disallowed scheme or non-public address."""


@dataclass
class Article:
    id: str
    url: str
    title: str
    standfirst: str
    published: datetime  # aware, UTC
    sections: list[str] = field(default_factory=list)
    source: str = "FT"  # the outlet, as sources.toml names it
    access: str = PAYWALLED  # FREE, UNLOCKED or PAYWALLED
    via: str = ""  # what unlocks it, when UNLOCKED: "FT Edit"

    @property
    def readable(self) -> bool:
        return self.access in (FREE, UNLOCKED)

    def to_dict(self) -> dict:
        """As `fetch` prints it and pending.json keeps it."""
        return {"id": self.id, "source": self.source, "access": self.access, "via": self.via, "headline": self.title,
                "standfirst": self.standfirst, "sections": list(self.sections), "url": self.url,
                "published": self.published.isoformat(timespec="seconds")}

    @classmethod
    def from_dict(cls, d: dict) -> "Article":
        return cls(d["id"], d["url"], d["headline"], d["standfirst"], datetime.fromisoformat(d["published"]), list(d["sections"]),
                   d.get("source", "FT"), d.get("access", PAYWALLED), d.get("via", ""))


def _clean(text: str | None) -> str:
    # Strip tags, unescape (catching double-escaped markup like &amp;lt;p&amp;gt;), strip again, then normalise.
    cleaned = _TAG.sub(" ", unescape(_TAG.sub(" ", text or "")))
    return " ".join(unescape(cleaned).split())


def _text(item: ET.Element, *tags: str) -> str:
    """All the text in the first of these children that has some, including any markup a feed left unescaped."""
    for tag in tags:
        el = item.find(tag)
        if el is not None and (text := "".join(el.itertext()).strip()):
            return text
    return ""


def _valid_link(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.netloc) and bool(parts.hostname)


def _is_tracking_param(key: str) -> bool:
    low = key.lower()
    return low in _TRACKING_PARAMS or low.startswith(_TRACKING_PREFIXES)


def article_id(link: str) -> tuple[str, str]:
    """An id and a clean link (no tracking query or fragment). For the FT, its content id."""
    parts = urlsplit(link.strip())
    host = (parts.hostname or "").lower()
    if (host == "ft.com" or host.endswith(".ft.com")) and (match := _UUID.search(parts.path)):
        uid = match.group(1)
        return uid, f"https://www.ft.com/content/{uid}"
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking_param(k)]
    query = urlencode(kept, doseq=True)
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
    return clean, clean


def _date(text: str) -> datetime | None:
    """RFC 822 (RSS) or ISO 8601 (Atom, Dublin Core), as UTC; None when it is neither."""
    if not text:
        return None
    try:
        d = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            d = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _atom_link(entry: ET.Element) -> str:
    for el in entry.findall(_ATOM + "link"):
        if el.get("rel", "alternate") == "alternate" and el.get("href"):
            return el.get("href", "").strip()
    return ""


def parse_feed(xml: bytes, section: str, source: str = "FT") -> list[Article]:
    """An RSS 2.0 or Atom feed's items. Ones without a valid link, headline or time are left out."""
    root = ET.fromstring(xml)
    out: list[Article] = []
    rss = list(root.iter("item"))
    for item in rss or root.iter(_ATOM + "entry"):
        if rss:
            link, title = _text(item, "link").strip(), _clean(_text(item, "title"))
            published = _date(_text(item, "pubDate", _DC + "date"))
            standfirst = _clean(_text(item, "description"))
        else:
            link, title = _atom_link(item), _clean(_text(item, _ATOM + "title"))
            published = _date(_text(item, _ATOM + "published", _ATOM + "updated"))
            standfirst = _clean(_text(item, _ATOM + "summary")) or _clean(_text(item, _ATOM + "content"))
        if not (_valid_link(link) and title and published):
            continue
        uid, url = article_id(link)
        out.append(Article(uid, url, title, standfirst[:600], published, [section], source))
    return out


def merge(articles: Iterable[Article]) -> list[Article]:
    """One article per id; an article in several feeds keeps every section and the richest standfirst. Newest first."""
    seen: dict[str, Article] = {}
    for a in articles:
        if a.id in seen:
            existing = seen[a.id]
            for s in a.sections:
                if s not in existing.sections:
                    existing.sections.append(s)
            if len(a.standfirst) > len(existing.standfirst):
                existing.standfirst = a.standfirst
        else:
            seen[a.id] = Article(a.id, a.url, a.title, a.standfirst, a.published, list(a.sections), a.source, a.access, a.via)
    return sorted(seen.values(), key=lambda a: a.published, reverse=True)


def _is_blocked_ip(addr: str) -> bool:
    """True for loopback, private (RFC 1918 / ULA), link-local, multicast, reserved, unspecified, or CGNAT IPs."""
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT


def _check_url(url: str) -> None:
    """Validates scheme, host, and every DNS-resolved IP against SSRF targets."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise SSRFError(f"invalid URL: {url!r}") from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
        raise SSRFError(f"disallowed URL: {url!r}")
    host = parts.hostname
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise urllib.error.URLError(exc) from exc
        if not infos:
            raise SSRFError(f"no address resolved for {host!r}")
        for info in infos:
            addr = info[4][0]
            if _is_blocked_ip(addr):
                raise SSRFError(f"blocked address {addr} for {host!r}")
    else:
        if _is_blocked_ip(host):
            raise SSRFError(f"blocked address {host}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def http_error_302(self, req, fp, code, msg, headers):
        raw = headers.get("location") or headers.get("uri")
        if raw:
            target = urljoin(req.full_url, raw.strip())
            try:
                _check_url(target)
            except BaseException:
                fp.close()
                raise
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        try:
            _check_url(target)
        except BaseException:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def _inflate(data: bytes, wbits: int, max_bytes: int) -> bytes:
    dec = zlib.decompressobj(wbits)
    out = dec.decompress(data, max_bytes + 1)
    if len(out) > max_bytes or dec.unconsumed_tail:
        raise ValueError(f"feed exceeds {max_bytes} bytes after decompression")
    tail = dec.flush()
    if len(out) + len(tail) > max_bytes:
        raise ValueError(f"feed exceeds {max_bytes} bytes after decompression")
    return out + tail


def _decompress(data: bytes, encoding: str, max_bytes: int = MAX_FEED_BYTES) -> bytes:
    """Safely decodes gzip/deflate Content-Encoding while capping the expanded output."""
    encodings = [e.strip().lower() for e in encoding.split(",") if e.strip()]
    out = data
    for enc in reversed(encodings):
        if enc == "identity":
            continue
        if enc in {"gzip", "x-gzip"}:
            with gzip.GzipFile(fileobj=io.BytesIO(out)) as gz:
                out = gz.read(max_bytes + 1)
            if len(out) > max_bytes:
                raise ValueError(f"feed exceeds {max_bytes} bytes after decompression")
        elif enc == "deflate":
            try:
                out = _inflate(out, zlib.MAX_WBITS, max_bytes)
            except zlib.error:
                out = _inflate(out, -zlib.MAX_WBITS, max_bytes)
        else:
            raise ValueError(f"unsupported Content-Encoding: {enc!r}")
    return out


def _read_limited(resp, max_bytes: int = MAX_FEED_BYTES) -> bytes:
    """Reads an HTTP response body up to max_bytes, failing fast if Content-Length exceeds it."""
    cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
    if cl:
        try:
            length = int(cl.strip())
        except ValueError:
            length = None
        if length is not None and length > max_bytes:
            raise ValueError(f"feed exceeds {max_bytes} bytes (Content-Length: {length})")
    buf = bytearray()
    while True:
        chunk = resp.read(min(65536, max_bytes + 1 - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"feed exceeds {max_bytes} bytes")
    return bytes(buf)


class FeedCache:
    """Persists ETag / Last-Modified validators and decompressed feed bodies for conditional GETs."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, str]] = {}
        self._dirty = False
        if self.path is not None:
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("ignoring unreadable feed cache %s: %s", self.path, exc)
            return
        if isinstance(raw, dict):
            for url, entry in raw.items():
                if isinstance(url, str) and isinstance(entry, dict) and isinstance(entry.get("body_gz_b64"), str):
                    self._entries[url] = {
                        k: v for k, v in entry.items()
                        if k in {"etag", "last_modified", "body_gz_b64"} and isinstance(v, str)
                    }

    def headers_for(self, url: str) -> dict[str, str]:
        with self._lock:
            entry = self._entries.get(url)
            if not entry or "body_gz_b64" not in entry:
                return {}
            headers: dict[str, str] = {}
            if entry.get("etag"):
                headers["If-None-Match"] = entry["etag"]
            if entry.get("last_modified"):
                headers["If-Modified-Since"] = entry["last_modified"]
            return headers

    def body_for(self, url: str, max_bytes: int = MAX_FEED_BYTES) -> bytes | None:
        with self._lock:
            entry = self._entries.get(url)
            encoded = entry.get("body_gz_b64") if entry else None
        if not encoded:
            return None
        try:
            compressed = base64.b64decode(encoded.encode("ascii"))
            with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as gz:
                body = gz.read(max_bytes + 1)
            return None if len(body) > max_bytes else body
        except Exception as exc:
            log.warning("ignoring corrupt cached body for %s: %s", url, exc)
            return None

    def update(self, url: str, body: bytes | None, etag: str | None = None, last_modified: str | None = None) -> None:
        if not (etag or last_modified):
            return
        with self._lock:
            if body is not None:
                entry: dict[str, str] = {
                    "body_gz_b64": base64.b64encode(gzip.compress(body, compresslevel=6)).decode("ascii")
                }
            else:
                entry = dict(self._entries.get(url, {}))
                if "body_gz_b64" not in entry:
                    return
            if etag:
                entry["etag"] = etag
            if last_modified:
                entry["last_modified"] = last_modified
            self._entries[url] = entry
            self._dirty = True

    def save(self) -> None:
        if self.path is None:
            return
        with self._lock:
            if not self._dirty:
                return
            payload = json.dumps(self._entries, ensure_ascii=False, indent=1)
            self._dirty = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            log.warning("could not persist feed cache %s: %s", self.path, exc)


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, SSRFError):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _TRANSIENT_HTTP
    if isinstance(exc, urllib.error.URLError):
        return not isinstance(exc.reason, SSRFError)
    return isinstance(exc, (TimeoutError, ConnectionError, http.client.HTTPException, OSError))


def _download(
    url: str,
    timeout: float = 20,
    *,
    cache: FeedCache | None = None,
    retries: int = FETCH_RETRIES,
    max_bytes: int = MAX_FEED_BYTES,
) -> bytes:
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"}
    cached_body = cache.body_for(url, max_bytes=max_bytes) if cache is not None else None
    if cache is not None and cached_body is not None:
        headers.update(cache.headers_for(url))

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers=headers)

    for attempt in range(retries + 1):
        try:
            _check_url(url)
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310 - checked against SSRF above
                raw = _read_limited(resp, max_bytes=max_bytes)
                encoding = resp.headers.get("Content-Encoding", "") if resp.headers else ""
                body = _decompress(raw, encoding, max_bytes=max_bytes) if encoding else raw
                if cache is not None and resp.headers:
                    cache.update(url, body, resp.headers.get("ETag"), resp.headers.get("Last-Modified"))
                return body
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and cached_body is not None:
                if cache is not None and exc.headers:
                    cache.update(url, None, exc.headers.get("ETag"), exc.headers.get("Last-Modified"))
                try:
                    exc.close()
                except Exception:
                    pass
                return cached_body
            if attempt < retries and _is_transient(exc):
                try:
                    exc.close()
                except Exception:
                    pass
                delay = RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, RETRY_BASE_DELAY)
                log.warning("feed %s returned %d; retrying in %.2fs (%d/%d)", url, exc.code, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            raise
        except Exception as exc:
            if attempt < retries and _is_transient(exc):
                delay = RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, RETRY_BASE_DELAY)
                log.warning("feed %s failed (%s); retrying in %.2fs (%d/%d)", url, exc, delay, attempt + 1, retries)
                time.sleep(delay)
                continue
            raise
    raise AssertionError("unreachable")


def _interleave_jobs(ordered_jobs: list[tuple[Source, str, str]]) -> list[int]:
    """Indices into ordered_jobs interleaved round-robin across outlets, putting unlocked feeds first per outlet."""
    buckets: dict[str, list[int]] = {}
    for idx, (s, _, url) in enumerate(ordered_jobs):
        bucket = buckets.setdefault(s.name, [])
        if s.unlocked and url == s.unlocked:
            bucket.insert(0, idx)
        else:
            bucket.append(idx)
    order: list[int] = []
    pos = 0
    while True:
        added = False
        for indices in buckets.values():
            if pos < len(indices):
                order.append(indices[pos])
                added = True
        if not added:
            break
        pos += 1
    return order


def fetch(
    sources: Iterable[Source],
    download: Callable[[str], bytes] = _download,
    *,
    cache_path: Path | str | None = None,
) -> tuple[list[Article], list[str]]:
    """Every feed's articles, merged and marked free, unlocked or paywalled, and a line for each feed that failed.

    A paywalled source's items are unlocked when its `unlocked` feed has them. When that feed
    fails, all of them count as paywalled: the brief never says an item opens when it may not.
    """
    sources = list(sources)
    jobs = [(s, section, url) for s in sources for section, url in s.feeds]
    jobs += [(s, s.unlocked_label, s.unlocked) for s in sources if s.unlocked]

    cache = FeedCache(cache_path) if cache_path is not None and download is _download else None
    host_sems: dict[str, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(MAX_PER_HOST))
    sem_lock = threading.Lock()

    def get_sem(url: str) -> threading.Semaphore:
        host = (urlsplit(url).hostname or "").lower()
        with sem_lock:
            return host_sems[host]

    def one(job: tuple[Source, str, str]) -> list[Article] | Exception:
        s, section, url = job
        try:
            with get_sem(url):
                xml = _download(url, cache=cache) if cache is not None else download(url)
            return parse_feed(xml, section, s.name)
        except Exception as exc:  # one feed failing must not stop the others
            return exc

    submit_order = _interleave_jobs(jobs)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {idx: pool.submit(one, jobs[idx]) for idx in submit_order}
        results = [futures[idx].result() for idx in range(len(jobs))]

    if cache is not None:
        cache.save()

    articles: list[Article] = []
    errors: list[str] = []
    unlocked: set[tuple[str, str]] = set()
    for (s, section, url), got in zip(jobs, results):
        if isinstance(got, Exception):
            log.warning("feed %s %s failed: %s", s.name, section, got)
            errors.append(f"{s.name} {section}: {got}")
            continue
        if s.unlocked and url == s.unlocked:
            unlocked |= {(s.name, a.id) for a in got}
        articles += got
    by_name = {s.name: s for s in sources}
    for a in articles:
        s = by_name[a.source]
        if s.access == FREE:
            a.access, a.via = FREE, ""
        elif (a.source, a.id) in unlocked:
            a.access, a.via = UNLOCKED, s.unlocked_label
        else:
            a.access, a.via = PAYWALLED, ""
    return merge(articles), errors


def in_window(articles: Iterable[Article], start: datetime, end: datetime) -> list[Article]:
    return [a for a in articles if start < a.published <= end]
