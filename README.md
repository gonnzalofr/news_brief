# news_brief

A morning brief of world news for one reader, from the FT and a handful of free outlets. Every
day at 07:00 it reads their public feeds, has a model pick and summarise every story worth
knowing, keeps the brief as a page, indexes it for search and topics, compiles a Sunday weekly
edition, and pushes the top three headlines to the phone through ntfy. It runs as one hardened
Docker image, reached privately over Tailscale or a local reverse proxy.

## What a brief holds

- **Every story that matters**, with no fixed number: a busy night gives a long brief. Each has a
  short summary, a **weight** from two to five strokes (how far beyond today it is likely to
  matter), its **topics** in small capitals, **links to the other stories** in the same brief
  that share a topic, its place, the time it was published, and quiet controls to **Save** or
  **Mark read**.
- **Also**: smaller news, one line each.
- **For later** (for the weekend on Saturdays and Sundays): up to six pieces of analysis, opinion
  and long reads worth reading, from across the outlets.
- **Only what the reader can open.** Every link opens in full: free outlets, and the FT
  pieces the reader's FT Edit licence opens. Each item shows where it is from beside its
  headline: the outlet (`BBC`, `Guardian`) or `FT Edit`.
- When several outlets report the same event it is one story: the headline links to one
  version, and *Also reported by* links the others the reader can open (`DW, CNBC (1, 2)`).
- **Paywalled FT stories are replaced, not shown.** The model still reads every FT headline;
  when a paywalled one matters, it links a free or FT Edit report of the same event instead.
  When no other outlet in the feeds has the story yet, it is left out. (Briefs from before
  0.5.0 still show their `FT · paywalled` items.)

Beyond the daily page, the server offers:

- **Archive, search and topics**: past briefs at `/<YYYY-MM-DD>` and `/archive`, full-text search
  across headlines, summaries, lines, reads and outlets at `/search`, a topic directory at
  `/topics`, and per-topic timelines at `/topic/<slug>`, powered by an incremental, rebuildable
  SQLite FTS5 sidecar index (`DATA_DIR/index.sqlite3`).
- **The Week in Brief**: an auto-compiled Sunday weekly review at `/weekly` and
  `/weekly/<YYYY-Www>` grouping weight 4–5 developments, active topics and places, the weekend
  reading room, and daily editions—with optional editorial synthesis via `fetch-weekly` /
  `ingest-weekly`.
- **Synced reading list & Obsidian export**: bookmark stories or reads into `DATA_DIR/saved.json`,
  review, archive or copy them at `/saved`, or export deterministic YAML-frontmatter Markdown
  notes for Obsidian via `python -m brief export` and `/api/brief/<YYYY-MM-DD>.md`.
- **Morning audio briefing & private podcast**: compile a calm 3–5 minute British-English
  newsreader script, synthesise it through any OpenAI-compatible, Piper or Kokoro HTTP TTS
  endpoint (`TTS_URL`), listen inline on the brief page, or subscribe via `/podcast.xml`.
- **Syndication feeds**: Atom 1.0 (`/feed.xml`), JSON Feed 1.1 (`/feed.json`), and private
  podcast RSS (`/podcast.xml`), linked for autodiscovery in every page's `<head>`.

## Where the news comes from

Public RSS and Atom feeds, listed in [`brief/sources.toml`](brief/sources.toml), the one file to
edit to add, drop or change an outlet (or point `SOURCES_FILE` at your own copy, to change it
without rebuilding the image). A feed item has a headline, a one-line standfirst, a link and a
time; that is all the model sees, and the summaries are built only from it. Nothing here logs in
anywhere or reads the full articles: no keys, no cookies, no scraping.

| Outlet | Feeds | Why |
| --- | --- | --- |
| FT | world, the regions, the economy, companies, markets, technology, climate, opinion; FT Edit | The reader's paper; paywalled except FT Edit |
| BBC | world, business, technology | Broadest free general news in English, careful with facts |
| Guardian | world, Europe, business, economics, AI, opinion, the long read | No paywall; deep world and Europe desks, a dedicated AI section, its columnists |
| DW | top stories, Europe, business | The EU and Central and Eastern Europe from Berlin |
| Politico Europe | all | The EU institutions from the inside |
| Al Jazeera | all | The Middle East, Africa and South Asia, with reporters on the ground |
| CNBC | top news, economy, finance | Markets and the US economy as they move |
| Ars Technica | all | Technology and science by specialists, sober about AI |
| TechCrunch | AI | The AI industry day to day |
| The Conversation | global | Academics explaining the news in their field; free to read and republish |
| VoxEU | columns | Economists' columns on research and policy (CEPR) |
| ProPublica | all | Non-profit investigative journalism, long-form, mostly the US |
| Rest of World | latest | Technology outside the West |

Reuters and AP have no public feeds any more; France 24, Euronews, Semafor and NPR were checked
and are in the file, commented out. The BBC publishes no opinion, and the New York Times, the
Economist and Le Monde have paywalls (NYT Opinion is in the file, commented out, as paywalled).
No outlet gets a quota: the model ranks every item on its news value.

**The FT and FT Edit.** The reader's FT licence is FT Edit: the eight pieces a day the FT's
editors pick open in full, and any other FT article asks to subscribe. The FT publishes that
selection as a public feed, `https://www.ft.com/ft-edit?format=rss` (the stream behind
ft.com/ft-edit; the page itself refuses automated readers). Every FT item in that feed when the
brief is fetched is `unlocked` and shown as **FT Edit**; every other FT item is `paywalled`,
which the model uses only to judge what matters and to find another outlet's report of it. If
the FT Edit feed fails, every FT item counts as paywalled, so the brief never promises an
article opens when it may not. The feed has the same `https://www.ft.com/content/<id>` links as
the rest of ft.com, so that is the link the brief uses.

The brief covers what was published since the previous one (24 hours for the first, at most
`MAX_WINDOW_HOURS`, default 72), and also every FT Edit pick that is new since the last brief,
whenever it was published (the FT often publishes a pick the day before it is chosen);
`state.json` keeps the FT Edit ids the last brief saw, so each pick is offered once.

## Which model writes it

Claude first (`claude-opus-5-5`), then Gemini, then OpenAI. A model is skipped when it has no
key, errors, times out, declines, gets cut off, or answers with something that doesn't hold up
(unknown story ids, no stories). No provider is retried in a loop (`max_retries=0`). The brief's
footer says which model wrote it. If none can, the brief still goes out with the outlets' own
readable headlines and standfirsts, newest first, no weights, each with its outlet and access
label, and the push says so. A ChatGPT subscription (Go, Plus) has no API access: the OpenAI step
needs an API key from platform.openai.com.

Rough cost: one request a day, 30,000 to 90,000 tokens in (about 150 to 450 items from all the
outlets; a quiet Sunday was 175 items, 28,000 tokens) and 5,000 to 15,000 out (thinking
included). With Claude Opus 5.5 at $4 and $20 per million that is about 25 to 65 cents a day,
so $8 to $20 a month. `ANTHROPIC_EFFORT=low` spends less.

## Written by an agent

With `BRIEF_MODE=external`, `serve` keeps the pages, search, feeds, weekly edition, reading list,
`/healthz` and `/readyz`, but writes no brief and calls no model API. An agent on the same
machine writes it instead, through the container, in two steps:

```
docker exec news-brief python -m brief fetch > items.json
#   ... the agent writes answer.json ...
docker exec -i news-brief python -m brief ingest --model claude < answer.json
```

`fetch` reads the feeds over the same window as the daily run and prints one JSON object:
`fetch_id`, `brief` (the date, window, time zone, whether it is a weekend, any feed that failed),
`instructions` (`how`, `context`, `system` and `schema` from `brief/prompt.py`), and `items`
(id, source, access, via, headline, standfirst, sections, link and time of each item). It keeps
the items in `/data/pending.json` so the answer is checked against exactly what the agent saw.
`--output <path>` writes the JSON to a file; `--skip-if-today` prints `{"skipped": true, ...}`
and exits 0 when today's brief already exists; if every feed fails it exits 1 and pushes that
unless `--no-push`.

`ingest` reads the answer on stdin (or `--input <path>`) and checks it strictly against
`pending.json`. When it doesn't hold up, ingest saves nothing, keeps `pending.json`, prints every
problem on stderr and as `{"ok": false, "errors": [...]}` on stdout, and exits 2; the agent fixes
the answer and runs it again. When it does, the brief is saved, `pending.json` is cleared only if
its `fetch_id` still matches, the push is sent, and a JSON summary is printed.

- `--model <label>`: who wrote it, for the footer (*Written by claude.*); "an external agent"
  if not given.
- `--date <YYYY-MM-DD>`: the day it is filed under; the day of the fetch if not given.
- `--fetch-id <id>`: require `pending.json` to match this `fetch_id` (exit 2 if another fetch
  overwrote it).
- `--dry-run`: validate and print the summary without saving, updating state or pushing.
- `--no-push`: no ntfy push.
- `--fallback`: no answer is read; the outlets' own readable headlines go out, labelled, as when
  no model can write it. A window with no readable items always gives the empty brief this way.

The answer may be wrapped in a Markdown code fence. The Sunday weekly narrative follows the same
two-step pattern with `fetch-weekly` and `ingest-weekly`.

## HTTP routes

| Route | Format | What it serves |
| --- | --- | --- |
| `/` | HTML | Latest morning brief (or empty archive before the first run) |
| `/<YYYY-MM-DD>` | HTML | Brief for a given date, with previous/next day links |
| `/archive` | HTML | Reverse-chronological list of all saved briefs |
| `/search` | HTML | Full-text search (`?q=...&limit=...`) across all briefs via SQLite FTS5 |
| `/topics` | HTML | Index of all topics across the archive |
| `/topic/<slug>` | HTML | Chronological timeline of stories tagged with `<slug>` |
| `/weekly` | HTML | Latest ISO-week Sunday edition ("The Week in Brief") |
| `/weekly/<YYYY-Www>` | HTML | Sunday edition for a specific ISO week |
| `/saved` | HTML | Synced reading list (active and archived items, Markdown copy) |
| `/feed.xml` | Atom 1.0 | Syndication feed of recent briefs |
| `/feed.json` | JSON Feed 1.1 | JSON Feed of recent briefs |
| `/podcast.xml` | RSS 2.0 + iTunes | Private podcast feed for generated audio briefings |
| `/audio/<YYYY-MM-DD>.<ext>` | Audio (`mp3`/`wav`/`ogg`) | Morning audio file with HTTP `Range`, `If-Range`, and strong `ETag` |
| `/api/latest.json` | JSON | Latest brief digest (404 before first brief) |
| `/api/brief/<YYYY-MM-DD>.json` | JSON | Single brief JSON payload |
| `/api/brief/<YYYY-MM-DD>.md` | Markdown | Canonical Obsidian-ready Markdown with YAML frontmatter |
| `/api/status.json` | JSON | Brief counts, latest metadata, and freshness status |
| `/api/saved` | JSON | `GET` list (`?status=all\|active\|archived`, optional `page`/`limit`), `POST` upsert |
| `/api/saved.md`, `/api/saved/<id>.md` | Markdown | Reading list or single saved item as Obsidian Markdown |
| `/api/saved/<id>` | JSON | `PATCH` (`{"archived": bool}`) or `DELETE` saved item |
| `/api/saved/archive`, `/api/saved/remove` | JSON | `POST` archive toggle or removal by `id` or `url` |
| `/api/weekly/latest.json`, `/api/weekly/<YYYY-Www>.json` | JSON | Weekly edition structured payload |
| `/healthz` | JSON | Process liveness (200 OK) |
| `/readyz` | JSON | Readiness (200 when a brief was published within 26 hours, else 503) |

## CLI commands

```
python -m brief --version                          # print VERSION and exit
python -m brief serve                              # HTTP server + daily scheduler (unless BRIEF_MODE=external)
python -m brief run [--no-push]                    # write today's brief now with the model APIs
python -m brief fetch [--output PATH] [--no-push] [--skip-if-today]
python -m brief ingest [--input PATH] [--model LABEL] [--date YYYY-MM-DD] [--fetch-id ID] [--dry-run] [--no-push] [--fallback]
python -m brief latest [--json]                    # latest brief as text or JSON digest
python -m brief check-sources [--json]             # validate all feeds in sources.toml without mutating state
python -m brief export [--date YYYY-MM-DD] [--markdown | --obsidian DIR [--saved-only]]
python -m brief saved [list | add | archive | unarchive | remove] [--json]
python -m brief audio [YYYY-MM-DD] [--script-only] [--force] [--json]
python -m brief fetch-weekly [--week YYYY-Www] [--output PATH] [--skip-if-exists]
python -m brief ingest-weekly [--input PATH] [--model LABEL] [--week YYYY-Www] [--fetch-id ID] [--dry-run]
python -m brief sample [--out sample.html] [--tweaks]
```

## Run it

Python 3.13.

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env              # fill in at least one API key; export it, or use your shell's dotenv
.venv/bin/python -m brief run --no-push    # write today's brief now, into ./data
.venv/bin/python -m brief serve            # the pages on :4960, and the brief daily at BRIEF_TIME
.venv/bin/python -m brief sample --tweaks  # render samples/sample-brief.json to sample.html, no network
python3 -m unittest discover -s tests -t .
```

`.env.example` lists every setting with a comment.

## The page

Editorial: EB Garamond throughout, a letterspaced nameplate, the lead set large, then a hairline
index. Light and dark follow the phone, or are chosen with the *Auto · Light · Dark* switch at
the top right of every page, remembered in that browser (`localStorage`, key `brief-theme`).
`BRIEF_TWEAKS=1` adds a bar for trying fonts, type scale, headline weight, accent hue, density
and motion live; *Show values* gives the CSS to put back into `brief/render.py`.

The icon is a sun rising over a line of text, on the page's teal: `brief/static/favicon.svg`
(lighter teal in dark mode), with PNG fallbacks, `favicon.ico` and a 180px `apple-touch-icon`
for the phone's home screen. `python3 tools/icons.py` draws them all from the same shapes.

## Deployment

`deploy/compose.yaml` runs the image (`ghcr.io/gonnzalofr/news-brief:0.6.0`) with a read-only
root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, a 32 MiB `/tmp` tmpfs, 256 MiB
memory cap, 128 PID cap, port `4960` on loopback only, and a persistent volume mounted at
`/data`. Put `.env` (copied from `.env.example`, `chmod 600`) beside it. See `AGENTS.md` for the
release process.

## Layout

```
brief/
  __main__.py     CLI entry point (all subcommands and --version)
  config.py       settings from the environment, and the sources file
  sources.toml    the outlets and their feeds: edit this one
  feeds.py        public RSS/Atom fetch (SSRF-safe, conditional ETag cache), merge, access labels
  prompt.py       what the model is asked, and the JSON schema of its answer
  llm.py          Claude, Gemini, OpenAI (no-retry SDK chain) and secret scrubbing
  model.py        the brief as data; lenient/strict validation; topic links; JSON digest
  render.py       the broadsheet page, archive, unified footer nav, and tweaks bar
  export.py       canonical Obsidian-friendly Markdown exporter (briefs and saved lists)
  index.py        rebuildable SQLite FTS5 sidecar index for archive, search, and topics
  syndication.py  Atom 1.0, JSON Feed 1.1, single-brief JSON, /api/status.json, health/readiness
  weekly.py       Sunday weekly edition compilation, narrative fetch/ingest, JSON API, HTML
  saved.py        synced reading list store, /saved page, /api/saved* handlers, CLI
  audio.py        spoken script compiler, streaming TTS synthesis, Range helper, /podcast.xml
  job.py          one morning: feeds, model, save, push, optional TTS_AUTO
  external.py     the same morning with an agent as the writer: fetch, then ingest
  scheduler.py    once a day at BRIEF_TIME, catching up after a late start
  server.py       bounded HTTP/1.1 server, strict SHA-256 CSP, gzip, ETag, all routes
  store.py        atomic fsynced JSON storage, advisory locks, state.json, pending.json
  notify.py       the ntfy push
  static/         the icon, as SVG, PNG and ICO
docs/
  superpowers/    public-safe architecture specs and implementation plans
tools/icons.py    draws the icon
tests/            unittest suite (no network, no keys)
samples/          one real brief, for design work and the tests
deploy/           hardened Docker Compose service file
```
