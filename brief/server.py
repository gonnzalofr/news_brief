"""HTTP/1.1 server: /, /<YYYY-MM-DD>, /archive, /search, /topics, /topic/<slug>,
/feed.xml, /feed.json, /api/latest.json, /api/brief/<YYYY-MM-DD>.json, /api/status.json,
/healthz and /readyz."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import re
from collections import Counter
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import audio, render, saved, syndication, weekly
from .config import Config
from .index import SearchHit, TopicEntry, TopicSummary, slugify
from .model import Brief, digest
from .store import _DATE, Store

log = logging.getLogger(__name__)

SOCKET_TIMEOUT = 15
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"

_SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_COMPRESSIBLE = frozenset({"application/json", "application/atom+xml", "application/feed+json", "application/rss+xml", "image/svg+xml"})

# The icon (tools/icons.py draws it): path -> file in brief/static, and its type.
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC = {
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon-32.png": ("favicon-32.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("apple-touch-icon.png", "image/png"),
}

# Supplementary rules for search, topic index, topic timelines and 404 pages, using render.CSS custom properties.
_EXTRA_CSS = """
<style>
.search-form { display: flex; gap: 10px; margin-bottom: calc(var(--section) * 0.65); }
.search-form input[type="search"] {
  flex: 1; min-width: 0; font: 400 var(--s-body)/1.3 var(--font-body); color: var(--ink);
  background: var(--bg); border: 0; border-bottom: 1px solid var(--ink); border-radius: 0;
  padding: 8px 4px; appearance: none;
}
.search-form input[type="search"]:focus { outline: none; border-bottom-color: var(--accent); }
.search-form button {
  font: 500 12px/1 var(--font-body); letter-spacing: 0.16em; text-transform: uppercase;
  color: var(--ink); background: none; border: 1px solid var(--line); border-radius: 2px;
  padding: 10px 16px; cursor: pointer;
}
.search-form button:hover { border-color: var(--ink); }
.search-form button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.search-meta { font-style: italic; font-size: var(--s-meta); color: var(--muted); margin: 0 0 12px; }
.topic-list { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--ink); }
.topic-list li a {
  display: grid; grid-template-columns: minmax(0, 1fr) auto auto; gap: 6px 18px; align-items: baseline;
  padding-block: 14px; border-bottom: 1px solid var(--line); text-decoration: none;
}
.topic-list .tname { font-family: var(--font-display); font-size: var(--s-head); font-weight: var(--weight-head); }
.topic-list .tmeta { font-style: italic; font-size: var(--s-meta); color: var(--muted); white-space: nowrap; }
.topic-list li a:hover .tname { text-decoration: underline; text-underline-offset: 3px; text-decoration-thickness: 1px; }
.topics a { text-decoration: none; color: inherit; }
.topics a:hover { color: var(--accent); text-decoration: underline; }
.kind { font-style: italic; font-size: 13px; color: var(--muted); }
.no a { text-decoration: none; color: inherit; }
.no a:hover { color: var(--accent); text-decoration: underline; }
.topic-chips { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px 14px; margin-top: 20px; font-size: var(--s-meta); }
.topic-chips a { color: var(--accent); text-decoration: none; }
.topic-chips a:hover { text-decoration: underline; }
@media (max-width: 560px) {
  .topic-list li a { grid-template-columns: minmax(0, 1fr) auto; }
  .topic-list .tdate { grid-column: 1 / -1; }
}
</style>
"""


def script_hashes(tweaks: bool = False) -> list[str]:
    """Compute CSP SHA-256 hashes dynamically from render.py's shell and script constants."""
    fragments: list[str] = [render._page("", "", tweaks)]
    for mod in (render, saved):
        for name, value in sorted(vars(mod).items()):
            if not isinstance(value, str):
                continue
            if mod is render and not tweaks and name == "TWEAKS":
                continue
            if "<script" in value.lower():
                fragments.append(value)
    seen: set[str] = set()
    hashes: list[str] = []
    for frag in fragments:
        for match in _SCRIPT_RE.finditer(frag):
            body = match.group(1)
            if not body:
                continue
            digest_b64 = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
            token = f"'sha256-{digest_b64}'"
            if token not in seen:
                seen.add(token)
                hashes.append(token)
    return hashes


def build_csp(tweaks: bool = False) -> str:
    """Build a strict Content-Security-Policy using SHA-256 hashes for inline scripts."""
    hashes = " ".join(script_hashes(tweaks)) or "'none'"
    return (
        "default-src 'none'; "
        "style-src 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        f"script-src {hashes}; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "media-src 'self'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )


CSP = build_csp(False)


def _etag(data: bytes) -> str:
    return f'W/"{hashlib.sha256(data).hexdigest()[:24]}"'


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag[2:] if etag.startswith(("W/", "w/")) else etag
    for raw in header.split(","):
        cand = raw.strip()
        if not cand:
            continue
        if cand == "*":
            return True
        if cand.startswith(("W/", "w/")):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def _is_compressible(ctype: str) -> bool:
    base = ctype.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in _COMPRESSIBLE


def _accepts_gzip(header: str | None) -> bool:
    if not header:
        return False
    wildcard_q: float | None = None
    for part in header.split(","):
        bits = [p.strip() for p in part.split(";") if p.strip()]
        if not bits:
            continue
        coding = bits[0].lower()
        q = 1.0
        for param in bits[1:]:
            if param.lower().startswith("q="):
                try:
                    q = float(param.split("=", 1)[1])
                except ValueError:
                    q = 0.0
        if coding in {"gzip", "x-gzip"}:
            return q > 0
        if coding == "*":
            wildcard_q = q
    return bool(wildcard_q and wildcard_q > 0)


def _safe_href(url: str) -> str:
    scheme = urlsplit(url).scheme.lower()
    if scheme in {"http", "https"} or url.startswith("/"):
        return render.e(url)
    return "#"


def _short_date(day_str: str, with_year: bool = False) -> str:
    try:
        d = date.fromisoformat(day_str)
        return f"{d.day} {d.strftime('%b %Y')}" if with_year else f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return day_str


def _topic_links(topics: tuple[str, ...]) -> str:
    links = []
    for t in topics:
        slug = slugify(t)
        if slug:
            links.append(f'<span><a href="/topic/{render.e(slug)}">{render.e(t)}</a></span>')
        else:
            links.append(f"<span>{render.e(t)}</span>")
    return f'<span class="topics">{"".join(links)}</span>' if links else ""


def _search_page(query: str, hits: list[SearchHit], top_topics: list[TopicSummary], tweaks: bool) -> str:
    e = render.e
    form = (
        '<form class="search-form" method="get" action="/search" role="search">'
        f'<input type="search" name="q" value="{e(query)}" placeholder="Search headlines, summaries, outlets…" '
        'aria-label="Search briefs" autocomplete="off">'
        '<button type="submit">Search</button></form>'
    )
    if query:
        if hits:
            count_line = f'<p class="search-meta">{len(hits)} result{"s" if len(hits) != 1 else ""} for “{e(query)}”</p>'
            rows = []
            for h in hits:
                anchor = f"/{e(h.date)}#s{h.pos}" if h.kind == "story" else f"/{e(h.date)}"
                kind_badge = {"story": render.meter(h.weight), "line": '<span class="kind">Also</span>', "read": '<span class="kind">For later</span>'}.get(h.kind, "")
                rel_parts = []
                if h.topics:
                    rel_parts.append(_topic_links(h.topics))
                if h.place:
                    rel_parts.append(f'<span class="when">{e(h.place)}</span>')
                rel_parts.append(f'<span class="see"><a href="{anchor}">In brief · {e(_short_date(h.date, with_year=True))}</a></span>')
                rel_html = f'<div class="rel">{"".join(rel_parts)}</div>'
                body_p = f"<p>{e(h.body)}</p>" if h.body else ""
                rows.append(
                    f'<article class="item"><div class="no"><a href="{anchor}">{e(_short_date(h.date))}</a>{kind_badge}</div>'
                    f'<div><h3><a href="{_safe_href(h.url)}" target="_blank" rel="noopener">{e(h.headline)}</a>'
                    f"{render.src(h.label, h.access)}</h3>{body_p}{rel_html}</div></article>"
                )
            content = f'{count_line}<div class="idx">{"".join(rows)}</div>'
        else:
            content = f'<p class="empty">No results for “{e(query)}”.</p>'
    else:
        chips = ""
        if top_topics:
            links = "".join(f'<a href="/topic/{e(t.slug)}">{e(t.name)} ({t.count})</a>' for t in top_topics)
            chips = f'<div class="topic-chips">{links}</div>'
        content = f'<p class="empty">Search across every brief’s stories, summaries, lines, reads and outlets.</p>{chips}'

    body = (
        f'{_EXTRA_CSS}<main class="sheet">'
        '<header class="plate"><div class="k">Archive</div><h1 class="n">Search</h1></header>'
        f"{form}{content}"
        '<footer class="foot"><nav>'
        '<a href="/">Latest brief</a><a href="/archive">All briefs</a>'
        '<a href="/weekly">Weekly</a><a href="/topics">Topics</a><a href="/feed.xml">Atom</a>'
        "</nav></footer></main>"
    )
    title = f"Search: {query} · Morning Brief" if query else "Search · Morning Brief"
    return render._page(title, body, tweaks)


def _topics_page(topics: list[TopicSummary], tweaks: bool) -> str:
    e = render.e
    by = f"{len(topics)} {'topic' if len(topics) == 1 else 'topics'} across the archive" if topics else ""
    if topics:
        lis = "".join(
            f'<li><a href="/topic/{e(t.slug)}">'
            f'<span class="tname">{e(t.name)}</span>'
            f'<span class="tmeta">{t.count} {"story" if t.count == 1 else "stories"}</span>'
            f'<span class="tmeta tdate">{e(_short_date(t.latest_date, with_year=True))}</span>'
            "</a></li>"
            for t in topics
        )
        content = f'<ol class="topic-list">{lis}</ol>'
    else:
        content = '<p class="empty">No topics indexed yet.</p>'
    body = (
        f'{_EXTRA_CSS}<main class="sheet">'
        f'<header class="plate"><div class="k">Index</div><h1 class="n">Topics</h1>'
        + (f'<div class="by">{e(by)}</div>' if by else "")
        + "</header>"
        f"{content}"
        '<footer class="foot"><nav>'
        '<a href="/">Latest brief</a><a href="/archive">All briefs</a>'
        '<a href="/weekly">Weekly</a><a href="/search">Search</a><a href="/feed.xml">Atom</a>'
        "</nav></footer></main>"
    )
    return render._page("Topics · Morning Brief", body, tweaks)


def _topic_page(slug: str, entries: list[TopicEntry], tweaks: bool) -> str:
    e = render.e
    counts = Counter(x.topic_name for x in entries if x.topic_name)
    name = counts.most_common(1)[0][0] if counts else slug
    latest = entries[0].date
    first = entries[-1].date
    span = _short_date(latest, with_year=True) if first == latest else f"{_short_date(first, with_year=True)} to {_short_date(latest, with_year=True)}"
    by = f"{len(entries)} {'story' if len(entries) == 1 else 'stories'} · {span}"

    rows = []
    for item in entries:
        anchor = f"/{e(item.date)}#s{item.pos}"
        rel_parts = []
        if item.topics:
            rel_parts.append(_topic_links(item.topics))
        if item.place:
            rel_parts.append(f'<span class="when">{e(item.place)}</span>')
        rel_parts.append(f'<span class="see"><a href="{anchor}">In brief · {e(_short_date(item.date, with_year=True))}</a></span>')
        summary_p = f"<p>{e(item.summary)}</p>" if item.summary else ""
        rows.append(
            f'<article class="item"><div class="no"><a href="{anchor}">{e(_short_date(item.date))}</a>'
            f"{render.meter(item.weight)}</div>"
            f'<div><h3><a href="{_safe_href(item.url)}" target="_blank" rel="noopener">{e(item.headline)}</a>'
            f'{render.src(item.label, item.access)}</h3>{summary_p}<div class="rel">{"".join(rel_parts)}</div></div></article>'
        )
    body = (
        f'{_EXTRA_CSS}<main class="sheet">'
        f'<header class="plate"><div class="k">Topic</div><h1 class="n">{e(name)}</h1>'
        f'<div class="by">{e(by)}</div></header>'
        f'<div class="idx">{"".join(rows)}</div>'
        '<footer class="foot"><nav>'
        '<a href="/topics">All topics</a><a href="/search">Search</a>'
        '<a href="/weekly">Weekly</a><a href="/archive">All briefs</a><a href="/">Latest brief</a>'
        "</nav></footer></main>"
    )
    return render._page(f"{name} · Morning Brief", body, tweaks)


def _not_found_page(tweaks: bool) -> str:
    body = (
        '<main class="sheet">'
        '<header class="plate"><div class="k">404</div><h1 class="n">Not found</h1></header>'
        '<p class="empty">Nothing at this address.</p>'
        '<footer class="foot"><nav>'
        '<a href="/">Latest brief</a><a href="/archive">All briefs</a>'
        '<a href="/weekly">Weekly</a><a href="/search">Search</a><a href="/topics">Topics</a>'
        "</nav></footer></main>"
    )
    return render._page("Not found · Morning Brief", body, tweaks)


def _load_static_cache() -> dict[str, tuple[bytes, str, str, bytes | None]]:
    cache: dict[str, tuple[bytes, str, str, bytes | None]] = {}
    for route, (filename, ctype) in STATIC.items():
        path = STATIC_DIR / filename
        try:
            raw = path.read_bytes()
        except OSError as exc:
            log.warning("Could not preload static asset %s: %s", path, exc)
            continue
        gz = gzip.compress(raw, compresslevel=6) if _is_compressible(ctype) else None
        cache[route] = (raw, ctype, _etag(raw), gz)
    return cache


def make_handler(cfg: Config, store: Store) -> type[BaseHTTPRequestHandler]:
    static_cache = _load_static_cache()
    csp_header = build_csp(cfg.tweaks)
    not_found_html = _not_found_page(cfg.tweaks).encode("utf-8")
    saved_store = saved.SavedStore(store.root)

    # Sync the SQLite FTS5 sidecar index once on server startup.
    try:
        store.index.sync()
    except Exception as exc:
        log.warning("Initial search index sync failed: %s", exc)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT
        server_version = "news-brief"
        sys_version = ""

        def log_message(self, fmt: str, *args: object) -> None:
            log.debug("%s %s", self.address_string(), fmt % args)

        def _security_headers(self, ctype: str) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Permissions-Policy", PERMISSIONS_POLICY)
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", csp_header)

        def _send(
            self,
            status: int,
            body: str | bytes,
            ctype: str = "text/html; charset=utf-8",
            cache: str = "no-cache",
            etag: str | None = None,
            precompressed: bytes | None = None,
            close_conn: bool = False,
        ) -> None:
            data = body.encode("utf-8") if isinstance(body, str) else body
            compressible = _is_compressible(ctype)
            allow_etag = status == HTTPStatus.OK and cache != "no-store"
            tag = (etag or _etag(data)) if allow_etag else None

            if tag and _etag_matches(self.headers.get("If-None-Match"), tag):
                self._sent = True
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache)
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
                self._security_headers(ctype)
                self.end_headers()
                return

            use_gzip = compressible and len(data) > 0 and _accepts_gzip(self.headers.get("Accept-Encoding"))
            if use_gzip:
                payload = precompressed if precompressed is not None else gzip.compress(data, compresslevel=6)
            else:
                payload = data

            self._sent = True
            if close_conn:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache)
            if close_conn:
                self.send_header("Connection", "close")
            if tag:
                self.send_header("ETag", tag)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self._security_headers(ctype)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _drain_small_body(self) -> None:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return
            try:
                remaining = int(raw_len.strip())
            except ValueError:
                return
            if not 0 < remaining <= 65536:
                return
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 8192))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass

        def _not_found(self) -> None:
            self._send(HTTPStatus.NOT_FOUND, not_found_html, cache="no-store")

        def _send_audio(self, file_path: Path, ctype: str) -> None:
            try:
                fh = open(file_path, "rb")
            except OSError:
                self._not_found()
                return
            with fh:
                try:
                    total = os.fstat(fh.fileno()).st_size
                    etag = audio.stream_etag(fh)
                except OSError:
                    self._not_found()
                    return
                cache = "private, max-age=86400"
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    self._sent = True
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", cache)
                    self.send_header("Accept-Ranges", "bytes")
                    self._security_headers(ctype)
                    self.end_headers()
                    return
                range_hdr = self.headers.get("Range")
                if_range = (self.headers.get("If-Range") or "").strip()
                if if_range and if_range != etag:
                    range_hdr = None
                parsed_range = audio.parse_byte_range(range_hdr, total)
                if parsed_range == "unsatisfiable":
                    self._sent = True
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", "0")
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", cache)
                    self._security_headers(ctype)
                    self.end_headers()
                    return
                if isinstance(parsed_range, tuple):
                    start, end = parsed_range
                    status = HTTPStatus.PARTIAL_CONTENT
                else:
                    start, end = 0, max(0, total - 1)
                    status = HTTPStatus.OK
                length = (end - start + 1) if total > 0 else 0
                self._sent = True
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                if status == HTTPStatus.PARTIAL_CONTENT:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(length))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self._security_headers(ctype)
                self.end_headers()
                if self.command == "HEAD" or length == 0:
                    return
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _brief(self, day: str, dates: list[str] | None = None) -> None:
            brief = store.load(day)
            if brief is None:
                self._not_found()
                return
            all_dates = store.index.dates() if dates is None else dates
            prev, nxt = store.neighbours(day, dates=all_dates)
            audio_url = audio.audio_url_for(cfg.data_dir, day)
            self._send(
                HTTPStatus.OK,
                weekly.with_footer_link(render.brief_page(brief, cfg.tz, prev, nxt, cfg.tweaks, audio_url=audio_url)),
            )

        def _recent_briefs(self, limit: int = syndication.DEFAULT_FEED_LIMIT) -> list[Brief]:
            out: list[Brief] = []
            for d in reversed(store.index.dates()):
                b = store.load(d)
                if b is not None:
                    out.append(b)
                    if len(out) >= limit:
                        break
            return out

        def _dispatch(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path in static_cache:
                raw, ctype, tag, gz = static_cache[path]
                self._send(HTTPStatus.OK, raw, ctype, "public, max-age=86400", etag=tag, precompressed=gz)
                return

            if path == "/healthz":
                payload = syndication.healthz_payload(store.state())
                self._send(HTTPStatus.OK, json.dumps(payload, ensure_ascii=False), "application/json", cache="no-store")
                return

            if path == "/readyz":
                ready, payload = syndication.readyz_payload(
                    store.state(), store.index.latest_meta(), store.pending_path, cfg.tz
                )
                status = HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE
                self._send(status, json.dumps(payload, ensure_ascii=False), "application/json", cache="no-store")
                return

            if path == "/api/status.json":
                payload = syndication.status_payload(store.state(), store.index.latest_meta(), cfg.tz)
                self._send(HTTPStatus.OK, json.dumps(payload, ensure_ascii=False), "application/json")
                return

            if path == "/api/latest.json":
                latest = store.latest()
                if latest is None:
                    self._send(HTTPStatus.NOT_FOUND, json.dumps({"error": "no brief yet"}), "application/json", cache="no-store")
                else:
                    self._send(HTTPStatus.OK, json.dumps(digest(latest, cfg.brief_url), ensure_ascii=False), "application/json")
                return

            if path.startswith("/api/brief/") and path.endswith(".json"):
                day = path[len("/api/brief/") : -len(".json")]
                brief = store.load(day)
                if brief is None:
                    self._send(HTTPStatus.NOT_FOUND, json.dumps({"error": "brief not found"}), "application/json", cache="no-store")
                else:
                    self._send(
                        HTTPStatus.OK,
                        json.dumps(syndication.brief_json(brief, cfg.brief_url), ensure_ascii=False),
                        "application/json",
                    )
                return

            if path == "/api/weekly/latest.json" or (path.startswith("/api/weekly/") and path.endswith(".json")):
                target = None if path == "/api/weekly/latest.json" else unquote(path[len("/api/weekly/") : -len(".json")])
                payload = weekly.api_payload(store, target, cfg.brief_url)
                if payload is None:
                    self._send(HTTPStatus.NOT_FOUND, json.dumps({"error": "weekly edition not found"}), "application/json", cache="no-store")
                else:
                    self._send(HTTPStatus.OK, json.dumps(payload, ensure_ascii=False), "application/json")
                return

            saved_resp = saved.dispatch_get(path, parsed.query, saved_store, cfg.tweaks)
            if saved_resp is not None:
                status, body, ctype, cache = saved_resp
                self._send(status, body, ctype, cache=cache)
                return

            if path.startswith("/api/"):
                self._send(HTTPStatus.NOT_FOUND, json.dumps({"error": "not found"}), "application/json", cache="no-store")
                return

            if path == "/feed.xml":
                xml_bytes = syndication.atom_feed(self._recent_briefs(), cfg.brief_url)
                self._send(HTTPStatus.OK, xml_bytes, "application/atom+xml; charset=utf-8")
                return

            if path == "/feed.json":
                body = syndication.json_feed(self._recent_briefs(), cfg.brief_url)
                self._send(HTTPStatus.OK, body, "application/feed+json; charset=utf-8")
                return

            if path == "/podcast.xml":
                xml_bytes = audio.podcast_feed(cfg.data_dir, store=store, base_url=cfg.brief_url)
                self._send(HTTPStatus.OK, xml_bytes, "application/rss+xml; charset=utf-8")
                return

            if parsed.path.startswith("/audio/"):
                resolved = audio.resolve_audio_file(cfg.data_dir, parsed.path[len("/audio/") :])
                if resolved is None:
                    self._not_found()
                else:
                    self._send_audio(*resolved)
                return

            if path == "/":
                dates = store.index.dates()
                if dates:
                    self._brief(dates[-1], dates=dates)
                else:
                    self._send(HTTPStatus.OK, weekly.with_footer_link(render.archive_page([], cfg.tweaks)))
                return

            if path == "/archive":
                self._send(HTTPStatus.OK, weekly.with_footer_link(render.archive_page(store.archive_entries(), cfg.tweaks)))
                return

            if path == "/search":
                qs = parse_qs(parsed.query, keep_blank_values=False)
                q = (qs.get("q") or [""])[0].strip()
                limit = 50
                raw_limit = (qs.get("limit") or [""])[0].strip()
                if raw_limit:
                    try:
                        limit = max(1, min(int(raw_limit), 200))
                    except ValueError:
                        limit = 50
                hits = store.index.search(q, limit=limit) if q else []
                top_topics = [] if q else store.index.topics()[:12]
                self._send(HTTPStatus.OK, _search_page(q, hits, top_topics, cfg.tweaks))
                return

            if path == "/topics":
                self._send(HTTPStatus.OK, _topics_page(store.index.topics(), cfg.tweaks))
                return

            if path.startswith("/topic/"):
                raw_slug = unquote(path[len("/topic/") :])
                if "/" in raw_slug:
                    self._not_found()
                    return
                slug = slugify(raw_slug)
                entries = store.index.topic_timeline(slug) if slug else []
                if not entries:
                    self._not_found()
                    return
                self._send(HTTPStatus.OK, _topic_page(slug, entries, cfg.tweaks))
                return

            if path == "/weekly" or path.startswith("/weekly/"):
                target = None if path == "/weekly" else unquote(path[len("/weekly/") :])
                page = weekly.render_route(store, cfg.tz, target, cfg.tweaks)
                if page is None:
                    self._not_found()
                else:
                    self._send(HTTPStatus.OK, page)
                return

            day = path.lstrip("/")
            if _DATE.match(day):
                self._brief(day)
                return

            self._not_found()

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def _handle_mutation(self, method: str) -> None:
            self._sent = False
            try:
                parsed = urlsplit(self.path)
                path = parsed.path.rstrip("/") or "/"
                resp = saved.dispatch_mutation(method, path, self.headers, self.rfile, cfg, saved_store)
                if resp is None:
                    self._drain_small_body()
                    status = HTTPStatus.NOT_FOUND if path.startswith("/api/") else HTTPStatus.METHOD_NOT_ALLOWED
                    err = "not found" if status == HTTPStatus.NOT_FOUND else "method not allowed"
                    self._send(status, json.dumps({"error": err}), "application/json", cache="no-store", close_conn=True)
                    return
                status, body, ctype, cache, close_conn = resp
                if close_conn:
                    self._drain_small_body()
                self._send(status, body, ctype, cache=cache, close_conn=close_conn)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception:
                log.exception("Unhandled error handling %s %s", method, self.path)
                if self._sent:
                    self.close_connection = True
                    return
                try:
                    self._send(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        json.dumps({"error": "internal server error"}),
                        "application/json",
                        cache="no-store",
                        close_conn=True,
                    )
                except Exception:
                    self.close_connection = True

        def do_POST(self) -> None:  # noqa: N802
            self._handle_mutation("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle_mutation("DELETE")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle_mutation("PATCH")

        def do_GET(self) -> None:  # noqa: N802
            self._sent = False
            try:
                self._dispatch()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception:
                log.exception("Unhandled error handling %s", self.path)
                if self._sent:
                    self.close_connection = True
                    return
                try:
                    if self.path.startswith(("/api/", "/healthz", "/readyz")):
                        self._send(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            json.dumps({"error": "internal server error"}),
                            "application/json",
                            cache="no-store",
                        )
                    else:
                        self._send(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            render._page(
                                "Error · Morning Brief",
                                '<main class="sheet"><header class="plate"><div class="k">500</div>'
                                '<h1 class="n">Something went wrong</h1></header>'
                                '<p class="empty">Could not load this page just now.</p>'
                                '<footer class="foot"><nav><a href="/">Latest brief</a>'
                                '<a href="/archive">All briefs</a></nav></footer></main>',
                                cfg.tweaks,
                            ),
                            cache="no-store",
                        )
                except Exception:
                    self.close_connection = True

    return Handler


def serve(cfg: Config, store: Store) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(cfg, store))
    httpd.daemon_threads = True
    return httpd
