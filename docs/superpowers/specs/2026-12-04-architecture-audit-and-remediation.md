# Architecture Audit & Remediation Specification

**Date:** 4 Dec 2026
**Release target:** `v0.6.0`
**Scope:** End-to-end 6-level architecture audit, security and reliability hardening, broadsheet editorial UX redesign (removal of the unlabelled floating read checkbox), and CI/Docker/documentation alignment for `news_brief`.

---

## 1. Context & Goals

`news_brief` grew from a minimal single-page morning brief (`v0.5.0`) into a multi-feature personal news platform adding full-text search and topics (`brief/index.py`), Atom and JSON Feed syndication (`brief/syndication.py`), the Sunday weekly edition (`brief/weekly.py`), a synced reading list and Obsidian Markdown exporter (`brief/saved.py`, `brief/export.py`), and morning audio briefings with a private podcast RSS feed (`brief/audio.py`).

Before cutting `v0.6.0`, a 6-level architecture audit identified security, concurrency, storage, editorial UX, and deployment seams across the codebase. This specification defines the target invariants and remediation scope across five cohesive PRs.

### Non-Goals

- Adding new third-party runtime dependencies beyond the pinned official LLM SDKs in `requirements.txt`.
- Introducing multi-user authentication, databases outside SQLite/JSON, or external job queues.
- Scraping full article HTML or relaxing the public-feeds-only and readable-links-only editorial rules in `AGENTS.md`.

---

## 2. Six-Level Architecture Audit Findings & Target Invariants

### Level 1 — Feed Ingestion, LLM Pipeline, Notifications & Scheduler

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `brief/feeds.py` | Potential SSRF via DNS rebinding, CGNAT/NAT64 ranges, or redirects; unbounded slow-loris reads; XML entity expansion risk; missing conditional caching. | Enforce public-IP-only DNS pinning, block private/CGNAT (`100.64.0.0/10`)/NAT64 (`64:ff9b::/96`) ranges, validate every redirect hop, enforce real socket + monotonic transfer deadlines (`TRANSFER_TIMEOUT`), cap wire and decompressed payloads at 5 MiB, reject XML DOCTYPE/entity expansion, and maintain atomic conditional `ETag`/`If-Modified-Since` caching (`feed-cache.json`). |
| `brief/llm.py` | SDK default retry loops could stall morning runs and violate the no-retry invariant; raw exception strings could leak API keys or tokens into persisted `failures`. | Configure every SDK (`Claude`, `Gemini`, `OpenAI`) with `max_retries=0` and bounded 180 s timeouts; scrub all configured secrets (raw and URL-encoded) and sensitive query parameters via `llm.scrub_secrets()` before truncation. |
| `brief/notify.py` | HTTP redirects on ntfy calls could leak `NTFY_TOKEN`; error logs could expose secret topic paths. | Block redirects on ntfy calls, validate URLs and tokens strictly, preserve subpath URLs, and scrub secrets from error outputs. |
| `brief/job.py`, `brief/external.py`, `brief/model.py` | Concurrent `ingest` races could double-publish or clobber a newer `pending.json`; null JSON fields could raise uncaught type errors; `TTS_AUTO` was parsed in config but unwired. | Guard `ingest` with `.ingest.lock`, compare-and-delete `pending.json` via `store.clear_pending(expected_fetch_id=...)`, validate pending metadata strictly, coerce model nulls safely, and invoke best-effort non-fatal `audio.generate_audio(brief, cfg)` in `job.publish()` when `cfg.tts_auto` and `cfg.tts_url` are set and `brief.stories` is non-empty. |
| `brief/scheduler.py` | DST transitions and transient catch-up errors could skip or drift daily schedules. | Compare timezone-aware instants accurately across DST boundaries and retry catch-up safely on error without crashing the loop. |

### Level 2 — Storage, SQLite FTS5 Index, Audio & Weekly Compilation

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `brief/store.py` | Unfenced concurrent writes to briefs, state, or pending files risked torn reads or lost updates; malformed date strings risked path issues. | Enforce strict calendar-date validation (`valid_date`), advisory locking (`file_lock`: `threading.Lock` + POSIX `fcntl.flock`), durable `fsync` + `os.replace` writes, and corrupt `state.json` quarantine without silent data loss on transient I/O errors. |
| `brief/index.py` | Blanket recovery on any `sqlite3.Error` risked deleting a healthy DB on transient lock/I/O errors; SQLite temp files could fail under `read_only: true`. | Set `PRAGMA temp_store = MEMORY`, trigger destructive rebuild only on genuine corruption (`SQLITE_CORRUPT`/`SQLITE_NOTADB` or explicit corruption messages), use atomic rebuild + incremental mtime/size sync, and serve archive/search/topic reads in O(1)/indexed queries. |
| `brief/audio.py` | Buffering full TTS audio in RAM risked OOM inside the 256 MiB container; HTTP redirects could leak `TTS_API_KEY`; repeated Range requests re-hashed files. | Stream TTS responses directly to a temp file in 64 KiB chunks (`_synthesize_to_file`), block redirects (`_NoRedirectHandler`), validate Content-Type and audio magic bytes (`mp3`/`wav`/`ogg`), persist sidecar SHA-256 `etag` + `(bytes, mtime_ns)` for cached strong ETags, and parse native WAV/MP3/Ogg durations. |
| `brief/weekly.py` | Full-store scans for weekly views, week-mismatch misfiling, and missing size caps on narrative ingest. | Load at most the 7 days of an ISO week (`O(7)`), enforce narrative field caps and `MAX_INGEST_BYTES`, merge readable `also` links deduplicated by canonical URL, and drop legacy HTML footer-injection shims. |

### Level 3 — Broadsheet Editorial UX Redesign ("White Cube" Removal) & HTTP Server

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `brief/render.py` | An unlabelled 14×14 px floating read checkbox (visually a stray "white cube") sat in the lead `.top` row and cluttered the `#NN` + weight-meter gutter. | Remove `.mark` / `_read_box` completely. Place a quiet, labelled `Mark read` / `Read` button (`.read-btn` with inline checkmark SVG and `aria-pressed`) inside each story's `.rel` metadata row alongside `Save`. Keep the `#NN` + weight-meter gutter strictly clean. |
| `brief/render.py`, `brief/saved.py`, `brief/weekly.py` | `<style>` tags were injected inside `<body>` by `/saved`, `/weekly`, and `BRIEF_TWEAKS=1`; footer navigation diverged across routes; `_save_btn()` emitted raw URLs/IDs that failed to match canonicalised `SavedStore` entries. | Inject all page CSS (including `_SAVED_CSS`, `_WEEKLY_CSS`, `server._EXTRA_CSS`, and `TWEAKS_CSS`) into `<head>` via `render._page(..., extra_css=...)`. Unify footer navigation through `render.footer_nav()` across every HTML route. Emit `saved.canonical_url()` and `saved._normalise_id()` in `render._save_btn()` so `SAVE_JS` matches stored bookmarks reliably. |
| `brief/render.py` (accessibility & typography) | Inconsistent zero-padded dates, low contrast on empty weight bars (`--empty`), missing `:focus-visible` outlines on some controls. | Standardise British unpadded dates (`2 Nov`, `4 Dec 2026`), improve `--empty` and `--visited` contrast, ensure `:focus-visible` across links/buttons/inputs/selects/summaries, and preserve clean `@media print` and 40 px coarse-pointer touch targets. |
| `brief/server.py`, `brief/syndication.py` | Unbounded worker threads; missing SVG CSP on `/favicon.svg`; RFC 9112 framing edge cases; unvalidated URLs in syndication HTML. | Bound concurrency with `_BoundedHTTPServer` (`MAX_WORKERS=64`, `REQUEST_QUEUE_SIZE=64`), serve strict SHA-256 CSP on all HTML routes (both `BRIEF_TWEAKS=0` and `1`), serve `SVG_CSP` on `/favicon.svg`, return `501 Not Implemented` on unsupported `Transfer-Encoding`, close connections safely on malformed/undrained framing, validate all external links through `render.safe_url()`, and remove Wave 1 compatibility shims. |

### Level 4 — Synced Reading List, Canonical Markdown Exporter & CLI

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `brief/export.py` | Markdown formatting was duplicated across CLI, HTTP API, and `saved.py`, causing subtle frontmatter drift. | Establish `brief/export.py` as the single canonical Obsidian Markdown exporter (NFKD ASCII kebab slugs, safe YAML scalars, escaped Markdown links, atomic `write_if_changed` with symlink refusal) consumed directly by `GET /api/brief/<date>.md`, `GET /api/saved*.md`, `saved.export_obsidian`, and `python -m brief export`. |
| `brief/saved.py` | Corrupt `saved.json` recovery risked silent data wipe on follow-up writes; CSRF origin check needed scheme awareness behind reverse proxies. | Quarantine corrupt `saved.json` by copying to `saved.json.corrupt.<utc-ts>` while keeping the original in place and raising `SavedStoreError` (HTTP 500) until operator recovery; enforce scheme-aware `Origin`/`Referer`/`Sec-Fetch-Site` CSRF validation and 16 KiB JSON payload caps. |
| `brief/__main__.py` | Subcommand flag shadowing (`--json`, `--archived`) and signal handling during shutdown needed tightening. | Eliminate parser flag shadowing via `argparse.SUPPRESS`, validate mutually exclusive flags cleanly, and perform graceful `SIGTERM`/`SIGINT` server and scheduler shutdown. |

### Level 5 — CI/CD, Container Hardening & Release Readiness

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `.github/workflows/ci.yml` | `if command -v ruff` silently skipped linting when `ruff` was absent; image smoke test ran unconfined and checked only 4 routes. | Install pinned `ruff==0.11.12` and run `ruff check --select E,F,W --ignore E501 brief tests` unconditionally; run the Docker smoke test with full production hardening (`--read-only`, `--tmpfs /tmp:noexec,nosuid,size=32m`, `--cap-drop=ALL`, `--security-opt no-new-privileges:true`, `--memory 256m`, `--pids-limit 128`) and assert status codes across all 15 HTTP routes plus `--version`. |
| `Dockerfile`, `deploy/compose.yaml`, `.dockerignore`, `.gitignore`, `.env.example` | Hardcoded `PORT` in `HEALTHCHECK`, missing `SQLITE_TMPDIR=/data`, compose missing `read_only` / `cap_drop` / `pids_limit` / new env vars, incomplete `.env.example`. | Parameterise `HEALTHCHECK` via `os.environ.get('PORT', '4960')`, set `SQLITE_TMPDIR=/data`, align `deploy/compose.yaml` with full container hardening and `ghcr.io/gonnzalofr/news-brief:0.6.0`, keep build context lean in `.dockerignore`, ignore local SQLite/env files in `.gitignore`, and document every `brief/config.py` variable in `.env.example`. |

### Level 6 — Documentation, Public-Repo Hygiene & Superpowers Workflow

| Area | Audit Finding | Target Invariant |
| --- | --- | --- |
| `README.md`, `CHANGELOG.md`, `AGENTS.md`, `VERSION`, `docs/superpowers/` | Documentation trailed the new routes, CLI commands, modules, and operational invariants; `AGENTS.md` contained host-specific release paths. | Bump `VERSION` to `0.6.0`, document every route, CLI command, and module in `README.md`, write a clear `0.6.0` changelog entry, keep `AGENTS.md` strictly public-safe with updated architectural invariants and a concise Superpowers workflow guide, and commit public-safe specs and plans under `docs/superpowers/`. |

---

## 3. Verification Criteria

1. `python -m compileall -q -f brief tests` exits 0 with zero syntax issues.
2. `ruff check --select E,F,W --ignore E501 brief tests` exits 0 with zero lint violations.
3. `python -W default -m unittest discover -s tests -t .` passes every unit and cross-PR integration test with zero failures and zero warnings.
4. Every HTML route (`/`, `/<date>`, `/archive`, `/search`, `/topics`, `/topic/<slug>`, `/saved`, `/weekly`, `/weekly/<iso>`, 404) renders zero `<style>` tags in `<body>`, zero inline `on*=` handlers, unified footer navigation, and 100% SHA-256 CSP script hash coverage for both `BRIEF_TWEAKS=0` and `BRIEF_TWEAKS=1`.
5. Public-repo scan confirms zero secrets, API keys, ntfy topics, tailnet names, or local machine paths in tracked files.
