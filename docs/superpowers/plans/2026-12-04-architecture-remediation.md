# Architecture Remediation Implementation Plan

**Goal:** Deliver `news_brief` `v0.6.0` by resolving all 6-level architecture audit findings across five sequential, reviewable pull requests: pipeline security, storage/index/audio/weekly hardening, editorial UX redesign and HTTP server hardening, saved reading list and canonical Markdown exporter/CLI polish, and cross-PR integration, CI/Docker hardening, docs, and Superpowers workflow alignment.

**Architecture:** Single-process Python 3.13 service backed by durable JSON files (`DATA_DIR/briefs/*.json`, `state.json`, `saved.json`), a rebuildable SQLite FTS5 sidecar index (`DATA_DIR/index.sqlite3`), atomic audio files (`DATA_DIR/audio/`), and a bounded stdlib `ThreadingHTTPServer` serving calm, server-rendered broadsheet HTML with strict SHA-256 Content-Security-Policy headers.

**Tech Stack:** Python 3.13 standard library (`sqlite3` FTS5, `http.server`, `urllib`, `xml.etree.ElementTree`, `zoneinfo`, `tomllib`), pinned official LLM SDKs (`anthropic`, `google-genai`, `openai`), Docker (`python:3.13-slim-trixie`, read-only rootfs), GitHub Actions CI (`ruff==0.11.12`, Docker Buildx).

**Spec:** [`docs/superpowers/specs/2026-12-04-architecture-audit-and-remediation.md`](../specs/2026-12-04-architecture-audit-and-remediation.md)

---

## Global Constraints

- **Public repository guardrail:** Zero API keys, ntfy topics, tailnet domains, passwords, private server hostnames, or local filesystem paths in code, tests, docs, specs, plans, or commit messages.
- **Editorial invariants (`AGENTS.md`):** Public RSS/Atom feeds only; FT Edit unlock evidence required; never show or link paywalled items; outlet attribution always derived from feeds; strict no-retry LLM failover; plain, calm British English with unpadded dates (`4 Dec 2026`, `22 Nov`).
- **Runtime constraints:** No new third-party runtime dependencies; read-only root filesystem compatibility (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, 256 MiB memory ceiling).
- **TDD discipline:** Write failing unit/integration tests before each behavioural change, verify the expected failure, implement the minimal clean fix, and confirm green.

## Review Focus

- Security boundaries: SSRF/DNS pinning, redirect blocking on authenticated endpoints (`notify`, `audio`), secret scrubbing before truncation, strict SHA-256 CSP across `BRIEF_TWEAKS=0` and `BRIEF_TWEAKS=1`, CSRF scheme matching, and RFC 9112 framing.
- Data safety: advisory locking (`file_lock`), durable `fsync` + `os.replace`, non-destructive handling of transient I/O errors vs genuine corruption in `store.py`, `index.py`, and `saved.py`.
- Integration hygiene: zero `<style>` in `<body>`, unified `render.footer_nav()`, canonical URL/ID matching in `_save_btn()`, single-source `brief/export.py`, and zero leftover compatibility shims.

---

## Tasks

### Task 1 (PR 1): Pipeline Security, Feed Hardening, LLM Failover & Scheduler Resilience

- **Files:** `brief/feeds.py`, `brief/llm.py`, `brief/notify.py`, `brief/job.py`, `brief/external.py`, `brief/model.py`, `brief/scheduler.py`, `brief/config.py`, `tests/test_feeds.py`, `tests/test_llm.py`, `tests/test_notify.py`, `tests/test_job.py`, `tests/test_external.py`, `tests/test_model.py`, `tests/test_config_scheduler.py`.
- **Key Interfaces:**
  - `feeds.fetch(sources, cache_path=...)` with SSRF/DNS pinning, CGNAT/NAT64 blocking, redirect validation, slow-loris socket + monotonic transfer deadlines, 5 MiB wire/decompressed caps, XML entity rejection, and atomic `FeedCache`.
  - `llm.scrub_secrets(text, secrets)` applied before truncation across `llm.py`, `job.py`, and `notify.py`; `max_retries=0` across `Claude`, `Gemini`, and `OpenAI`.
  - `external.ingest(..., fetch_id=..., dry_run=...)` locked with `.ingest.lock` and validated pending metadata; `scheduler.loop(...)` with DST-safe comparisons and catch-up error retry.
- **Verification:** `python -W default -m unittest tests.test_feeds tests.test_llm tests.test_notify tests.test_job tests.test_external tests.test_model tests.test_config_scheduler`

### Task 2 (PR 2): Durable Storage, SQLite FTS5 Recovery, Streaming Audio & Weekly Edition Hardening

- **Files:** `brief/store.py`, `brief/index.py`, `brief/audio.py`, `brief/weekly.py`, `tests/test_store.py`, `tests/test_index.py`, `tests/test_audio.py`, `tests/test_weekly.py`.
- **Key Interfaces:**
  - `store.file_lock`, `store.atomic_write_text`, `store.atomic_write_bytes`, `store.valid_date`, `store.clear_pending(expected_fetch_id=...)`, and corrupt `state.json` quarantine.
  - `index.BriefIndex` with `PRAGMA temp_store = MEMORY`, corruption-only recovery (`SQLITE_CORRUPT`/`SQLITE_NOTADB`), atomic rebuild, and O(1) archive/search/topic queries.
  - `audio._synthesize_to_file` (64 KiB streaming, `_NoRedirectHandler`, magic-byte validation), sidecar cached strong ETags (`audio.cached_etag`, `audio.stream_etag`), native WAV/MP3/Ogg duration parsing, and `audio.podcast_feed(..., base_url=...)`.
  - `weekly.compile_week` (`O(7)` loading, deduplicated `also` merging) and size-bounded `weekly.ingest_weekly`.
- **Verification:** `python -W default -m unittest tests.test_store tests.test_index tests.test_audio tests.test_weekly`

### Task 3 (PR 3): Broadsheet Editorial UX Redesign ("White Cube" Removal), Syndication & HTTP Server Hardening

- **Files:** `brief/render.py`, `brief/server.py`, `brief/syndication.py`, `tests/test_render.py`, `tests/test_server.py`, `tests/test_syndication.py`.
- **Key Interfaces:**
  - `render._read_btn(story)` replacing `.mark` / `_read_box` inside `.rel` alongside `_save_btn`; `render.footer_nav(current, prev_link, next_link)`; `render._page(title, body, tweaks, extra_css=...)`; `render.safe_url()` and `render.short_date()`.
  - `server._BoundedHTTPServer` (`MAX_WORKERS=64`, `REQUEST_QUEUE_SIZE=64`), `server.script_hashes(tweaks)` + `server.build_csp(tweaks)`, `server.SVG_CSP`, RFC 9112 framing checks, and `GET /api/brief/<YYYY-MM-DD>.md`.
  - `syndication.atom_feed` and `syndication.json_feed` with URL validation via `render.safe_url()`.
- **Verification:** `python -W default -m unittest tests.test_render tests.test_server tests.test_syndication`

### Task 4 (PR 4): Synced Reading List Hardening, Canonical Markdown Exporter & CLI Polish

- **Files:** `brief/export.py`, `brief/saved.py`, `brief/__main__.py`, `tests/test_saved.py`, `tests/test_cli.py`.
- **Key Interfaces:**
  - `export.format_brief_markdown`, `export.format_saved_item_markdown`, `export.format_saved_list_markdown`, `export.obsidian_slug`, `export.atomic_write`, `export.write_if_changed`.
  - `saved.SavedStore` with non-destructive corrupt backup (`saved.json.corrupt.<ts>`), `saved.check_csrf` (scheme-aware `Origin`/`Referer`/`Sec-Fetch-Site`), 16 KiB mutation cap, `501` on `Transfer-Encoding`, and `saved.dispatch_get`/`dispatch_mutation`.
  - `__main__.main` with clean flag scoping (`argparse.SUPPRESS`), `--version`, `check-sources`, `export`, `saved`, `audio`, `fetch-weekly`, `ingest-weekly`, and graceful signal shutdown.
- **Verification:** `python -W default -m unittest tests.test_saved tests.test_cli`

### Task 5 (PR 5): Cross-PR Integration Polish, CI/Docker Hardening, `v0.6.0` Release & Superpowers Docs

- **Files:** `brief/render.py`, `brief/saved.py`, `brief/weekly.py`, `brief/server.py`, `brief/external.py`, `brief/job.py`, `tests/test_integration.py`, `tests/test_server.py`, `tests/test_external.py`, `.github/workflows/ci.yml`, `Dockerfile`, `.dockerignore`, `.gitignore`, `deploy/compose.yaml`, `.env.example`, `VERSION`, `CHANGELOG.md`, `README.md`, `AGENTS.md`, `docs/superpowers/specs/2026-12-04-architecture-audit-and-remediation.md`, `docs/superpowers/plans/2026-12-04-architecture-remediation.md`.
- **Key Changes:**
  - Move `_SAVED_CSS`, `_WEEKLY_CSS`, and `TWEAKS_CSS` into `<head>` via `render._page(..., extra_css=...)` so zero `<style>` tags exist in `<body>` even with `BRIEF_TWEAKS=1`; unify footer nav via `render.footer_nav()` across `/saved`, `/weekly`, and error pages; drop `weekly.with_footer_link()`.
  - Normalise `data-url` and `data-id` in `render._save_btn()` via `saved.canonical_url()` and `saved._normalise_id()` so `SAVE_JS` matches stored items deterministically.
  - Remove Wave 1 compatibility shims in `server.py` (`_format_brief_markdown`, `podcast_accepts_base`) and `external.py` (`_clear_pending_if_matching`).
  - Wire opt-in best-effort `TTS_AUTO` synthesis in `job.publish()` wrapped in `try/except Exception` logging.
  - Enforce pinned `ruff==0.11.12` and hardened read-only multi-route smoke tests in `.github/workflows/ci.yml`; parameterise `Dockerfile` `HEALTHCHECK` and add `SQLITE_TMPDIR=/data`; harden `deploy/compose.yaml` and align `.dockerignore`, `.gitignore`, `.env.example`, `VERSION` (`0.6.0`), `CHANGELOG.md`, `README.md`, `AGENTS.md`, and `docs/superpowers/`.
- **Verification:**
  1. `python -m compileall -q -f brief tests`
  2. `ruff check --select E,F,W --ignore E501 brief tests`
  3. `python -W default -m unittest discover -s tests -t .`
  4. Public-repo safety scan for secrets, tailnet domains, and local machine paths.
