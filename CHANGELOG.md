# Changelog

## 0.6.1 (9 Dec 2026)

Reading marks follow what you open.

- Opening a story's article (a click or middle-click on its headline or an "Also reported by" link) now marks it read. `Mark read` still toggles, and following a link never marks a story unread. In-page `#` links do not count.
- `Save` and `Mark read` now always sit together on their own line under the story's topics and "Also here" links, in a new `.actions` row that hides itself when both buttons are hidden.

## 0.6.0 (4 Dec 2026)

Search and topics, feeds, the Sunday weekly edition, a synced reading list, morning audio briefings, and a comprehensive security, reliability, and editorial UX hardening pass.

### Features

- **Search, topic index, and SQLite FTS5 sidecar (`brief/index.py`)**: incremental full-text search at `/search`, topic directory at `/topics`, and per-topic timelines at `/topic/<slug>`, backed by a rebuildable `DATA_DIR/index.sqlite3` database synced automatically from `DATA_DIR/briefs/*.json`.
- **Syndication & JSON APIs (`brief/syndication.py`)**: Atom 1.0 (`/feed.xml`), JSON Feed 1.1 (`/feed.json`), single-brief JSON (`/api/brief/<YYYY-MM-DD>.json`), canonical Markdown (`/api/brief/<YYYY-MM-DD>.md`), and status telemetry (`/api/status.json`), with feed autodiscovery links in every page's `<head>`.
- **Sunday weekly edition (`brief/weekly.py`)**: automatic ISO-week compilation at `/weekly` and `/weekly/<YYYY-Www>` (plus `/api/weekly/latest.json` and `/api/weekly/<YYYY-Www>.json`), with optional narrative synthesis via `python -m brief fetch-weekly` and `ingest-weekly`.
- **Synced reading list & canonical Markdown / Obsidian export (`brief/saved.py`, `brief/export.py`)**: bookmark stories and reads into `DATA_DIR/saved.json`, manage them at `/saved`, `/api/saved*`, or `python -m brief saved`, and export deterministic YAML-frontmatter Obsidian notes via `python -m brief export` (`--markdown` or `--obsidian DIR`), `GET /api/brief/<date>.md`, or one-click copy in the browser.
- **Morning audio briefing & private podcast RSS (`brief/audio.py`)**: British-English newsreader script compiler, OpenAI-compatible / Piper / Kokoro HTTP TTS synthesis (`python -m brief audio`), HTTP `Range` audio serving at `/audio/<date>.<ext>`, private RSS 2.0 + iTunes podcast feed at `/podcast.xml`, and opt-in best-effort automatic synthesis via `TTS_AUTO=1`.
- **CLI utilities**: `python -m brief check-sources` (validates every configured feed without mutating state), `--skip-if-today` on `fetch`, `--fetch-id` and `--dry-run` on `ingest`, and `--version`.

### Editorial UX & Accessibility

- Replaced the unlabelled floating read checkbox ("white cube") with a calm, labelled `Mark read` / `Read` button inside each story's `.rel` metadata row alongside `Save`, keeping the `#NN` + weight-meter gutter uncluttered.
- Unified footer navigation (`render.footer_nav()`) and moved every page stylesheet (including `/saved`, `/weekly`, `/search`, `/topics`, and `BRIEF_TWEAKS=1`) into `<head>` so zero `<style>` tags appear inside `<body>`.
- Added British unpadded dates (`2 Nov`, `4 Dec 2026`), `:focus-visible` outlines across all interactive controls, improved contrast for empty weight-meter bars and visited links, print stylesheets, and canonical URL/ID matching between brief save buttons and `/api/saved`.

### Security, Reliability & Operations

- **Pipeline hardening**: SSRF protection with DNS pinning, CGNAT/NAT64 blocking, and redirect validation on public feeds (`brief/feeds.py`); slow-loris monotonic transfer deadlines and bounded wire/decompressed 5 MiB feed caps; conditional `ETag`/`If-Modified-Since` caching; XML entity-expansion rejection; no-retry LLM clients (`max_retries=0`) with bounded 180 s timeouts and unified secret scrubbing (`llm.scrub_secrets`); advisory file locks (`fcntl.flock` + `threading.Lock`) and fsynced atomic writes across briefs, state, pending, saved, and audio stores; catch-up retry on scheduler failure.
- **Storage, server & TTS hardening**: corruption-safe SQLite FTS5 recovery (preserving non-corruption errors, `PRAGMA temp_store = MEMORY`, and `SQLITE_TMPDIR=/data`), streaming 64 KiB TTS downloads with redirect blocking (`_NoRedirectHandler`), audio magic-byte validation, and bounded HTTP server concurrency (`MAX_WORKERS=64`, strict SHA-256 CSP across all routes, SVG CSP on `/favicon.svg`, CSRF origin/scheme checks, RFC 9112 framing checks).
- **CI, Docker & Superpowers workflow**: pinned `ruff` linting in CI, hardened read-only container smoke tests covering every route, `PORT`-aware Docker `HEALTHCHECK`, hardened `deploy/compose.yaml`, complete `.env.example`, and documented Superpowers spec/plan/TDD workflow in `AGENTS.md` and `docs/superpowers/`.

## 0.5.0 (25 Nov 2026)

Only what the reader can open.

- A paywalled item (an FT piece outside FT Edit) no longer gets a story, line or read of its
  own, and is no longer linked under *Also reported by*. The model still reads it: when it
  matters, the story links a free or FT Edit report of the same event instead; when there is
  none, it is left out.
- `ingest` rejects a paywalled id anywhere but a story's `also`; the model API path drops it.
- The no-model fallback lists only items the reader can open.

## 0.4.1 (22 Nov 2026)

- A switch at the top right of every page: Auto (follow the device), Light or Dark. The choice is
  remembered in the browser and applied before the page is drawn.

## 0.4.0 (22 Nov 2026)

More opinion and analysis, all free to read.

- New outlets: The Conversation, VoxEU, ProPublica and Rest of World; the Guardian adds its
  opinion section and the long read. (NYT Opinion and Semafor are in `sources.toml`, commented out.)
- "For later" holds up to six reads (was four); `ingest` accepts six.

## 0.3.0 (22 Nov 2026)

More outlets than the FT, each item labelled with where it is from, FT Edit for the FT, and an icon.

- Sources: the FT, BBC, Guardian, DW, Politico Europe, Al Jazeera, CNBC, Ars Technica and
  TechCrunch, all public RSS or Atom, listed in `brief/sources.toml` (or `SOURCES_FILE`).
  `FEEDS` is gone; the FT's sections are in that file.
- FT Edit: FT items in the FT Edit feed are `unlocked` and shown as **FT Edit**; the other FT
  items are shown as **FT · paywalled**. FT Edit picks new since the last brief are offered even
  when published before its window; `state.json` keeps the ids seen.
- The model ranks all outlets together on news value, merges reports of the same event into one
  story that links a readable version, and names the others under *Also reported by*.
- Every story, line and read has a `source`: required in the answer's schema and checked by
  `ingest` against the item's own source. A story whose id is paywalled while one of its `also`
  items is readable is rejected by `ingest` (and swapped by the model API path).
- `fetch` items carry `source`, `access` and `via`; `pending.json` is version 2, so a fetch made
  by 0.2.0 must be run again. `latest --json` and `/api/latest.json` add `source`, `access`,
  `label` and `also` to each item; nothing was removed.
- The headlines-only fallback includes every outlet, with labels.
- An icon: SVG favicon (lighter in dark mode), PNG and ICO fallbacks, apple-touch-icon.
- Briefs saved by earlier versions still load and show **FT**.

## 0.2.0 (21 Nov 2026)

An agent can write the brief instead of the model APIs.

- `BRIEF_MODE=external`: `serve` serves the pages but writes no brief, for an agent on the
  machine that writes it instead of the model APIs.
- `python -m brief fetch`: the window's FT items, the editor's instructions and the answer's
  schema as one JSON object; the items are kept in `/data/pending.json`.
- `python -m brief ingest`: checks an agent's answer against those items, listing every
  problem when it doesn't hold up, then saves and pushes the brief. `--fallback` sends the FT's
  own headlines.
- `python -m brief latest --json` and `GET /api/latest.json`: the latest brief as JSON.

## 0.1.0 (21 Nov 2026)

The first version.

- A brief every morning at `BRIEF_TIME` from the FT's public feeds, with no cap on the number of
  stories: weight, topics, links between related stories, place and time for each; one-line
  smaller news; reads for later.
- Written by Claude (`claude-opus-5-5`), or Gemini, or OpenAI when the one before fails; the FT's
  own headlines when none can.
- The editorial page, light and dark, an archive, and a tweaks bar for design work.
- An ntfy push with the top three headlines; `/healthz` and `/readyz` for the homelab.
