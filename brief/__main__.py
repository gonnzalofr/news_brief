"""python -m brief serve | run | fetch | ingest | latest | check-sources | export | sample"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import audio, config, external, feeds, job, notify, render, saved, scheduler, server, weekly
from .model import Brief, digest
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "samples" / "sample-brief.json"
VERSION_FILE = ROOT / "VERSION"
MAX_PROBLEMS = 40  # listed for the agent; the rest are counted
_TAG_SLUG = re.compile(r"[^a-z0-9]+")


def _version() -> str:
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _sample_tz() -> ZoneInfo:
    name = (os.environ.get("TZ") or "Europe/Amsterdam").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Europe/Amsterdam")


def _day(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date as YYYY-MM-DD: {value!r}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m brief", description="The morning brief.")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="the pages, and the brief every day at BRIEF_TIME unless BRIEF_MODE=external")
    run = sub.add_parser("run", help="write today's brief now, with the model APIs")
    run.add_argument("--no-push", action="store_true", help="don't send the ntfy push")

    fetch = sub.add_parser("fetch", help="read the feeds and print the items and instructions for an agent, as JSON")
    fetch.add_argument("--output", metavar="PATH", help="write the JSON here instead of to stdout")
    fetch.add_argument("--no-push", action="store_true", help="don't push when every feed fails")
    fetch.add_argument("--skip-if-today", action="store_true",
                       help="print {\"skipped\": true, \"date\": ...} and exit 0 if today's brief already exists")

    ingest = sub.add_parser("ingest", help="check an agent's answer against the fetched items and publish the brief")
    ingest.add_argument("--input", metavar="PATH", help="read the answer from here instead of stdin")
    ingest.add_argument("--model", default="", metavar="LABEL", help="who wrote it, for the footer (e.g. claude)")
    ingest.add_argument("--date", type=_day, metavar="YYYY-MM-DD", help="the day it is for; the fetch's day by default")
    ingest.add_argument("--no-push", action="store_true", help="don't send the ntfy push")
    ingest.add_argument("--fallback", action="store_true", help="publish the outlets' own headlines; no answer is read")
    ingest.add_argument("--fetch-id", default="", metavar="ID",
                        help="require pending.json to match this fetch_id; exit 2 if another run overwrote it")
    ingest.add_argument("--dry-run", action="store_true",
                        help="validate and print a summary without saving, updating state or pushing")

    latest = sub.add_parser("latest", help="the latest brief's headlines")
    latest.add_argument("--json", action="store_true", help="the whole brief as JSON: date, lead, stories, summaries")

    check = sub.add_parser("check-sources", help="validate all configured feeds and report counts without mutating state")
    check.add_argument("--json", action="store_true", help="report per-outlet counts and errors as JSON")

    export = sub.add_parser("export", help="export a brief or reading list as Obsidian-friendly Markdown with YAML frontmatter")
    export.add_argument("--date", type=_day, metavar="YYYY-MM-DD", help="the day to export; the latest brief by default")
    export.add_argument("--markdown", action="store_true", help="print as Markdown with YAML frontmatter")
    export.add_argument("--obsidian", metavar="DIR", help="write deterministic Obsidian vault notes into DIR")
    export.add_argument("--saved-only", action="store_true", help="with --obsidian, export only the saved reading list")

    saved.register_cli(sub)

    aud = sub.add_parser("audio", help="compile a spoken script or synthesise a daily audio briefing")
    aud.add_argument("date", nargs="?", type=_day, metavar="YYYY-MM-DD", help="the day to synthesise; the latest brief by default")
    aud.add_argument("--script-only", action="store_true", help="print the compiled spoken script without calling TTS")
    aud.add_argument("--force", action="store_true", help="overwrite existing audio for this date")

    sample = sub.add_parser("sample", help="render samples/sample-brief.json to a file, with no network")
    sample.add_argument("--out", default="sample.html")
    sample.add_argument("--tweaks", action="store_true", help="include the tweaks bar")
    weekly.add_subcommands(sub)
    return parser


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1))


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.version:
        print(_version())
        return 0
    if not args.cmd:
        parser.error("the following arguments are required: cmd")
    # Logs go to stderr, so stdout holds only what a command prints (JSON for fetch, ingest, latest --json).
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)

    if args.cmd == "sample":
        brief = Brief.from_dict(json.loads(SAMPLE.read_text(encoding="utf-8")))
        Path(args.out).write_text(render.brief_page(brief, _sample_tz(), tweaks=args.tweaks), encoding="utf-8")
        print(args.out)
        return 0

    cfg = config.load()
    if args.cmd == "check-sources":
        return _check_sources(cfg, args)

    store = Store(cfg.data_dir)
    if args.cmd == "run":
        try:
            brief = job.run(cfg, store, push=not args.no_push)
        except job.NoFeeds as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"{brief.date}: {len(brief.stories)} stories, written by {brief.writer or 'no model'}")
        for f in brief.failures:
            print(f"  failed: {f}")
        return 0
    if args.cmd == "fetch":
        return _fetch(cfg, store, args)
    if args.cmd == "ingest":
        return _ingest(cfg, store, args)
    if args.cmd == "latest":
        return _latest(cfg, store, args)
    if args.cmd == "export":
        return _export(cfg, store, args)
    if args.cmd in weekly.COMMANDS:
        return weekly.dispatch(cfg, store, args)
    if args.cmd == "saved":
        return saved.cli_saved(cfg, args)
    if args.cmd == "audio":
        return _audio(cfg, store, args)
    return _serve(cfg, store)


def _fetch(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    try:
        out = external.fetch(cfg, store, push=not args.no_push, fetch=feeds.fetch, send=notify.send,
                             skip_if_today=args.skip_if_today)
    except job.NoFeeds as exc:
        print(exc, file=sys.stderr)
        return 1
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        logging.info("wrote %s", args.output)
    else:
        print(text)
    return 0


def _ingest(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    try:
        meta, candidates = external.load_pending(store)
        external.check_fetch_id(meta, args.fetch_id)
        text = None
        if not args.fallback and candidates:
            text = Path(args.input).read_text(encoding="utf-8") if args.input else sys.stdin.read()
        brief, pushed = external.ingest(cfg, store, text, writer=args.model, day=args.date or "", fallback=args.fallback,
                                        push=not args.no_push, send=notify.send,
                                        fetch_id=args.fetch_id, dry_run=args.dry_run)
    except external.NoPending as exc:
        print(exc, file=sys.stderr)
        _print_json({"ok": False, "errors": [str(exc)]})
        return 1
    except external.Invalid as exc:
        shown = exc.problems[:MAX_PROBLEMS]
        if len(exc.problems) > len(shown):
            shown.append(f"and {len(exc.problems) - len(shown)} more")
        print(f"The answer was not accepted ({exc}). Nothing was saved; {store.pending_path} is kept, so fix "
              "these and run ingest again:", file=sys.stderr)
        for p in shown:
            print(f"- {p}", file=sys.stderr)
        _print_json({"ok": False, "errors": shown, "pending": str(store.pending_path)})
        return 2
    except OSError as exc:
        print(f"Can't read the answer: {exc}", file=sys.stderr)
        _print_json({"ok": False, "errors": [f"can't read the answer: {exc}"]})
        return 1
    summary: dict[str, object] = {
        "ok": True,
        "date": brief.date,
        "writer": brief.writer,
        "stories": len(brief.stories),
        "lines": len(brief.lines),
        "reads": len(brief.reads),
        "top_headlines": [s.headline for s in brief.stories[:3]],
        "page": f"{cfg.brief_url}/{brief.date}" if cfg.brief_url else "",
        "pushed": pushed,
    }
    if args.dry_run:
        summary["dry_run"] = True
    _print_json(summary)
    return 0


def _check_sources(cfg: config.Config, args: argparse.Namespace) -> int:
    articles, feed_errors = feeds.fetch(cfg.sources)
    by_source: dict[str, list[feeds.Article]] = {}
    for a in articles:
        by_source.setdefault(a.source, []).append(a)

    matched_errors: set[int] = set()
    outlets: list[dict[str, object]] = []
    for s in cfg.sources:
        items = by_source.get(s.name, [])
        sections = [sec for sec, _ in s.feeds] + ([s.unlocked_label] if s.unlocked else [])
        outlet_errors: list[str] = []
        for idx, err in enumerate(feed_errors):
            if any(err.startswith(f"{s.name} {sec}:") for sec in sections) or err.startswith(f"{s.name}:"):
                outlet_errors.append(err)
                matched_errors.add(idx)
        feeds_total = len(sections)
        feeds_ok = max(0, feeds_total - len(outlet_errors))
        unlocked_count = sum(1 for a in items if a.access == feeds.UNLOCKED)
        paywalled_count = sum(1 for a in items if a.access == feeds.PAYWALLED)
        readable_count = sum(1 for a in items if a.readable)
        entry: dict[str, object] = {
            "name": s.name,
            "access": s.access,
            "feeds_total": feeds_total,
            "feeds_ok": feeds_ok,
            "items": len(items),
            "readable": readable_count,
            "unlocked": unlocked_count,
            "paywalled": paywalled_count,
            "errors": outlet_errors,
        }
        if s.unlocked:
            entry["unlocked_label"] = s.unlocked_label
            entry["unlocked_match_rate"] = round(unlocked_count / len(items), 4) if items else 0.0
        outlets.append(entry)

    ok = bool(articles) and not feed_errors
    total_readable = sum(1 for a in articles if a.readable)
    if args.json:
        _print_json({
            "ok": ok,
            "total_items": len(articles),
            "readable_items": total_readable,
            "feed_errors": feed_errors,
            "outlets": outlets,
        })
        return 0 if ok else 1

    for o in outlets:
        detail = ""
        if "unlocked_label" in o:
            rate_pct = float(o["unlocked_match_rate"]) * 100
            detail = (
                f" ({o['unlocked']} {o['unlocked_label']} / {o['paywalled']} paywalled, "
                f"{rate_pct:.1f}% {o['unlocked_label']} match rate)"
            )
        elif o["access"] == feeds.PAYWALLED:
            detail = f" ({o['paywalled']} paywalled)"
        print(f"{o['name']}: {o['items']} items{detail} [{o['feeds_ok']}/{o['feeds_total']} feeds ok]")
        for err in o["errors"]:
            print(f"  error: {err}")
    unmatched = [err for idx, err in enumerate(feed_errors) if idx not in matched_errors]
    for err in unmatched:
        print(f"error: {err}")
    print(f"Total: {len(articles)} items across {len(outlets)} outlets ({total_readable} readable), "
          f"{len(feed_errors)} feed error{'' if len(feed_errors) == 1 else 's'}")
    return 0 if ok else 1


def _md_escape(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


def _when_local(published: str, tz: ZoneInfo) -> str:
    try:
        return datetime.fromisoformat(published).astimezone(tz).strftime("%a %H:%M")
    except ValueError:
        return published


def format_markdown(brief: Brief, tz: ZoneInfo, brief_url: str = "") -> str:
    """Formats a Brief as Obsidian-friendly Markdown with YAML frontmatter."""
    day = date.fromisoformat(brief.date)
    short_date = f"{day.day} {day.strftime('%b %Y')}"
    heading_date = f"{day.strftime('%a')} {short_date}"

    sources: list[str] = []
    for item in [*brief.stories, *brief.lines, *brief.reads]:
        if item.source and item.source not in sources:
            sources.append(item.source)

    tags: list[str] = ["news-brief"]
    for s in brief.stories:
        for t in s.topics:
            slug = _TAG_SLUG.sub("-", t.lower()).strip("-")
            if slug and slug not in tags:
                tags.append(slug)

    fm = [
        "---",
        f"title: {json.dumps(f'Morning Brief — {short_date}', ensure_ascii=False)}",
        f"date: {brief.date}",
        f"issued: {json.dumps(brief.issued, ensure_ascii=False)}",
        f"writer: {json.dumps(brief.writer or 'no model', ensure_ascii=False)}",
        f"stories: {len(brief.stories)}",
        f"lines: {len(brief.lines)}",
        f"reads: {len(brief.reads)}",
        f"candidates: {brief.candidates}",
    ]
    if sources:
        fm.append("sources:")
        fm.extend(f"  - {json.dumps(src, ensure_ascii=False)}" for src in sources)
    fm.append("tags:")
    fm.extend(f"  - {tag}" for tag in tags)
    if brief_url:
        fm.append(f"url: {json.dumps(f'{brief_url}/{brief.date}', ensure_ascii=False)}")
    fm.append("---")

    out = [
        "\n".join(fm),
        f"# Morning Brief — {heading_date}",
        f"*Written by {brief.writer}.*" if brief.writer else "*The outlets’ own headlines (no model).*",
    ]

    if not brief.stories:
        out.append("Nothing new since the last brief.")
    else:
        story_blocks = ["## Stories"]
        for i, s in enumerate(brief.stories, 1):
            lines = [f"### {i}. [{_md_escape(s.headline)}]({s.url}) — {s.label}"]
            meta_parts: list[str] = []
            if s.weight:
                meta_parts.append(f"Weight {s.weight}/5")
            if s.place:
                meta_parts.append(s.place)
            if s.topics:
                meta_parts.append(", ".join(s.topics))
            if s.published:
                meta_parts.append(_when_local(s.published, tz))
            if meta_parts:
                lines.append(f"*{' · '.join(meta_parts)}*")
            if s.summary:
                lines.append("")
                lines.append(s.summary)
            if s.also:
                also_links = ", ".join(f"[{_md_escape(a.label)}]({a.url})" for a in s.also)
                lines.append("")
                lines.append(f"*Also reported by* {also_links}")
            story_blocks.append("\n".join(lines))
        out.append("\n\n".join(story_blocks))

    if brief.lines:
        items = [f"- {x.text} ([{_md_escape(x.label)}]({x.url}))" for x in brief.lines]
        out.append("## Also\n\n" + "\n".join(items))

    if brief.reads:
        heading = "## For the weekend" if day.weekday() >= 5 else "## For later"
        items = [
            f"- **[{_md_escape(r.headline)}]({r.url})** ({r.label})" + (f" — {r.note}" if r.note else "")
            for r in brief.reads
        ]
        out.append(heading + "\n\n" + "\n".join(items))

    if brief.failures:
        notes = "\n".join(f"> - {f}" for f in brief.failures)
        out.append("> [!warning] Run notes\n" + notes)

    return "\n\n".join(out) + "\n"


def _export(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    if args.obsidian:
        return saved.cli_export_obsidian(cfg, store, args)
    brief = store.load(args.date) if args.date else store.latest()
    if brief is None:
        print(f"No brief for {args.date}." if args.date else "No brief yet.", file=sys.stderr)
        return 1
    sys.stdout.write(format_markdown(brief, cfg.tz, cfg.brief_url))
    return 0


def _audio(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    brief = store.load(args.date) if args.date else store.latest()
    if brief is None:
        print(f"No brief for {args.date}." if args.date else "No brief yet.", file=sys.stderr)
        return 1
    try:
        result = audio.generate_audio(brief, cfg, script_only=args.script_only, force=args.force)
    except audio.AudioError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.script_only:
        sys.stdout.write(result.script)
        return 0
    meta = result.meta or {}
    dur = audio.format_itunes_duration(int(meta.get("duration_seconds", 0)))
    status = "already exists at" if result.skipped else "wrote"
    print(f"{result.date}: {status} {result.audio_path} ({meta.get('bytes', 0)} bytes, ~{dur})")
    return 0


def _latest(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    brief = store.latest()
    if brief is None:
        print("No brief yet.", file=sys.stderr)
        return 1
    if args.json:
        _print_json(digest(brief, cfg.brief_url))
        return 0
    print(f"{brief.date}: {len(brief.stories)} stories, written by {brief.writer or 'no model'}")
    for s in brief.stories[:3]:
        print(f"• {s.headline}")
    return 0


def start_scheduler(cfg: config.Config, store: Store, stop: threading.Event) -> threading.Thread | None:
    """The daily run at BRIEF_TIME; none when BRIEF_MODE=external, where an agent writes the brief."""
    if cfg.mode == "external":
        return None
    has_today = lambda: store.load(datetime.now(cfg.tz).date().isoformat()) is not None  # noqa: E731
    worker = threading.Thread(
        target=scheduler.loop, args=(cfg.run_at, cfg.tz, lambda: job.run(cfg, store), has_today, stop), daemon=True
    )
    worker.start()
    return worker


def _serve(cfg: config.Config, store: Store) -> int:
    stop = threading.Event()
    httpd = server.serve(cfg, store)
    worker = start_scheduler(cfg, store, stop)

    def shutdown(*_: object) -> None:
        stop.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if worker:
        logging.info("serving on %s:%d; brief daily at %s %s", cfg.host, cfg.port, cfg.run_at.strftime("%H:%M"), cfg.tz.key)
    else:
        logging.info("serving on %s:%d; BRIEF_MODE=external, so the brief comes from `fetch` and `ingest`", cfg.host, cfg.port)
    try:
        httpd.serve_forever()
    finally:
        stop.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
