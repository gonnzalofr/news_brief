# Working on news_brief

For anyone, human or coding agent, changing this code. `README.md` says what it does; this file
is how to change it safely.

## Rules

- **This repository is public.** No API key, ntfy topic, tailnet domain, password, private host
  name, or local machine path goes in code, docs, specs, plans, commit messages, history, or CI
  logs. Real values live only in `.env` on the host. Inspect `git status` and the diff before
  every commit.
- **Only public feeds**, listed in `brief/sources.toml`. Don't add a login, a cookie, an API key
  or scraping of any article page. The summaries are built from headline and standfirst only,
  and the prompt says so; keep it that way so the brief never states something an outlet didn't.
  All feed fetches enforce SSRF checks (public IPs only, DNS pinning, CGNAT/NAT64 blocked,
  validated redirects), bounded response sizes (5 MiB wire and decompressed), and monotonic
  transfer deadlines.
- **The FT is FT Edit.** The reader's licence opens only the FT Edit selection; its public feed
  (`unlocked` in `sources.toml`) marks those items readable, every other FT item is paywalled,
  and when that feed fails all of them are. Never label an item readable without that evidence.
- **Only what the reader can open is shown.** A paywalled item never gets a place of its own
  and is never linked: it can only sit in a story's `also`, which helps the model find a free
  or FT Edit report of the same event to link instead. `model.from_model` drops the rest,
  `model.problems` rejects it, and the no-model fallback leaves it out.
- **Every item shows its outlet.** `source` and `access` come from the feeds, never from the
  model; the model's `source` is only checked against them (`model.problems`).
- **Claude, then Gemini, then OpenAI**, each through its own official SDK (`brief/llm.py`) with
  `max_retries=0` and bounded timeouts. A new provider is one more class with `configured()` and
  `complete()`, added to `providers()`. Any failure moves on to the next; no provider is retried
  in a loop. Error strings persisted to briefs, state, or notifications must pass through
  `llm.scrub_secrets()` before truncation.
- **Or an agent writes it** (`BRIEF_MODE=external`, `brief/external.py`): `fetch` hands it
  `prompt.SYSTEM`, `prompt.SCHEMA` and `prompt.AGENT`, and `ingest` checks the answer with
  `model.problems` (strict, every problem listed, read from `SCHEMA`) before the same
  `model.from_model`. The editorial rules stay in `prompt.py` for every writer; a rule added to
  `SYSTEM` that can be checked goes in `problems` too.
- **A brief always goes out.** If every model fails, the outlets' own readable headlines go out
  instead; only every feed failing stops a run, and that is pushed too. In external mode that is
  the agent's job (`ingest --fallback` when it can't write one); `/readyz` is the alarm if it
  doesn't. Optional `TTS_AUTO=1` synthesis runs best-effort after publish and must never block
  or fail brief delivery.
- **Model and feed text is untrusted.** Escape everything rendered into HTML (`render.e`),
  validate every external URL through `render.safe_url` (`http`/`https` only), and keep only ids
  that were in the input (`model.from_model`).
- **Strict SHA-256 CSP and `<head>` styles.** Zero inline `on*=` attributes, zero `<style>` tags
  inside `<body>` (pass per-page styles via `render._page(..., extra_css=...)`, including when
  `BRIEF_TWEAKS=1`), and every `<script>` block hashed in `server.script_hashes()` for both
  `BRIEF_TWEAKS=0` and `BRIEF_TWEAKS=1`. Serve `/favicon.svg` with its own restrictive `SVG_CSP`.
- **SQLite FTS5 & read-only rootfs compatibility.** `brief/index.py` uses `PRAGMA temp_store = MEMORY`,
  `Dockerfile` sets `SQLITE_TMPDIR=/data`, and the container runs with `read_only: true`,
  `cap_drop: [ALL]`, `no-new-privileges:true`, and a small `noexec,nosuid` `/tmp` tmpfs. Only
  recover/rebuild `index.sqlite3` on genuine SQLite corruption (`SQLITE_CORRUPT`/`SQLITE_NOTADB`),
  never on transient lock/IO errors.
- **Streaming TTS and redirect blocking.** `brief/audio.py` streams TTS audio directly to a temp
  file in 64 KiB chunks with magic-byte validation, atomic `fsync` + `os.replace`, and blocks
  HTTP redirects (`_NoRedirectHandler`) so `TTS_API_KEY` can never leak to another host.
- **Canonical Markdown export.** `brief/export.py` is the single source of truth for Obsidian
  Markdown formatting shared by `GET /api/brief/<date>.md`, `GET /api/saved*.md`, and
  `python -m brief export`.
- **Exact versions**: `requirements.txt` pins each runtime package; `deploy/compose.yaml` pins
  the release image tag. Do not add new runtime dependencies unless strictly justified.
- **Design**: the page's values are custom properties at the top of `render.CSS`; change them
  there, not in component rules. The tweaks bar must keep working (`BRIEF_TWEAKS=1`). Every page
  uses `render.footer_nav()`. The icon's shapes and colours are in `tools/icons.py`; run it and
  commit `brief/static/`.
- **Words**: plain and calm, British English, dates as `"22 Nov"` or `"4 Dec 2026"`.

## Superpowers workflow

For non-trivial features, refactors, or security/architecture changes, follow the Superpowers
plugin workflow:

1. **Brainstorm & spec**: write a concise, public-safe design specification under
   `docs/superpowers/specs/YYYY-MM-DD-<topic>.md` covering goals, non-goals, constraints, and
   verification criteria before touching code.
2. **Implementation plan**: write a concrete task plan under
   `docs/superpowers/plans/YYYY-MM-DD-<topic>.md` naming exact files, interfaces, tests, and
   verification commands.
3. **TDD red-green-refactor**: write failing unit/integration tests first, confirm they fail for
   the expected reason, implement the minimal clean change, and confirm the suite turns green.
4. **Independent code review**: review diffs against `AGENTS.md` invariants (public-repo hygiene,
   CSP, SSRF, concurrency, read-only rootfs, British English) before merging.
5. **Fresh verification before completion**: run compilation, linting, tests, and secret/path
   scans on the final tree before claiming done.

Never put secrets, tailnet domains, or local machine paths into `docs/superpowers/`.

## Before you push

```
python3 -m compileall -q -f brief tests
ruff check --select E,F,W --ignore E501 brief tests
python3 -W default -m unittest discover -s tests -t .   # no network, no keys
docker build --target runtime .                         # runs the suite again, in the image
```

Commit with one logical change per commit; the subject says what changed, the body why.

## Releasing

1. Update `VERSION`, `deploy/compose.yaml` image tag, and `CHANGELOG.md`, then commit and push
   to `main`.
2. Tag `v<VERSION>` (matching `VERSION`) and push the tag: CI builds, smoke-tests under
   production read-only hardening, and publishes `ghcr.io/gonnzalofr/news-brief:<VERSION>`.
3. Update the pinned image tag in your deployment compose file and pull/recreate the container.
