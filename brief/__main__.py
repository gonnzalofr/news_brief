"""python -m brief serve | run | fetch | ingest | latest | check-sources | export | saved | audio | fetch-weekly | ingest-weekly | sample"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import audio, config, export, external, feeds, job, notify, render, saved, scheduler, server, weekly
from .model import Brief, digest
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "samples" / "sample-brief.json"
VERSION_FILE = ROOT / "VERSION"
MAX_PROBLEMS = 40  # listed for the agent; the rest are counted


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

    exp = sub.add_parser("export", help="export a brief or reading list as Obsidian-friendly Markdown with YAML frontmatter")
    exp.add_argument("--date", type=_day, metavar="YYYY-MM-DD", help="the day to export; the latest brief by default")
    exp_fmt = exp.add_mutually_exclusive_group()
    exp_fmt.add_argument("--markdown", action="store_true", help="print as Markdown with YAML frontmatter")
    exp_fmt.add_argument("--obsidian", metavar="DIR", help="write deterministic Obsidian vault notes into DIR")
    exp.add_argument("--saved-only", action="store_true", help="with --obsidian, export only the saved reading list")

    saved.register_cli(sub)

    aud = sub.add_parser("audio", help="compile a spoken script or synthesise a daily audio briefing")
    aud.add_argument("date", nargs="?", type=_day, metavar="YYYY-MM-DD", help="the day to synthesise; the latest brief by default")
    aud.add_argument("--date", dest="date_opt", type=_day, metavar="YYYY-MM-DD", help="the day to synthesise; the latest brief by default")
    aud.add_argument("--script-only", action="store_true", help="print the compiled spoken script without calling TTS")
    aud.add_argument("--force", action="store_true", help="overwrite existing audio for this date")
    aud.add_argument("--json", action="store_true", help="print the result as JSON")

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
    if args.cmd == "export":
        if args.obsidian is not None and not args.obsidian.strip():
            parser.error("--obsidian requires a non-empty directory path")
        if args.saved_only and not args.obsidian:
            parser.error("--saved-only requires --obsidian DIR")
    if args.cmd == "audio" and args.date and args.date_opt and args.date != args.date_opt:
        parser.error("conflicting dates: positional date and --date differ")

    # Logs go to stderr, so stdout holds only what a command prints (JSON for fetch, ingest, latest --json).
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)

    if args.cmd == "sample":
        try:
            brief = Brief.from_dict(json.loads(SAMPLE.read_text(encoding="utf-8")))
        except OSError as exc:
            print(f"Can't read {SAMPLE}: {exc}", file=sys.stderr)
            return 1
        try:
            Path(args.out).write_text(render.brief_page(brief, _sample_tz(), tweaks=args.tweaks), encoding="utf-8")
        except OSError as exc:
            print(f"Can't write {args.out}: {exc}", file=sys.stderr)
            return 1
        print(args.out)
        return 0

    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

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
            print(f"  failed: {f}", file=sys.stderr)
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
        try:
            Path(args.output).write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"Can't write {args.output}: {exc}", file=sys.stderr)
            return 1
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


def format_markdown(brief: Brief, tz: ZoneInfo, brief_url: str = "") -> str:
    """Formats a Brief as Obsidian-friendly Markdown with YAML frontmatter."""
    return export.format_brief_markdown(brief, tz, brief_url)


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
    day = args.date or getattr(args, "date_opt", None)
    as_json = bool(getattr(args, "json", False))
    brief = store.load(day) if day else store.latest()
    if brief is None:
        msg = f"No brief for {day}." if day else "No brief yet."
        print(msg, file=sys.stderr)
        if as_json:
            _print_json({"ok": False, "error": msg})
        return 1
    try:
        result = audio.generate_audio(brief, cfg, script_only=args.script_only, force=args.force)
    except (audio.AudioError, OSError) as exc:
        print(exc, file=sys.stderr)
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        return 1
    if args.script_only:
        if as_json:
            _print_json({
                "ok": True,
                "date": result.date,
                "script": result.script,
                "words": len(result.script.split()),
                "duration_seconds": audio.estimate_duration_seconds(result.script),
            })
        else:
            sys.stdout.write(result.script)
        return 0
    meta = result.meta or {}
    if as_json:
        _print_json({
            "ok": True,
            "date": result.date,
            "audio_path": str(result.audio_path) if result.audio_path else "",
            "meta_path": str(result.meta_path) if result.meta_path else "",
            "skipped": result.skipped,
            "bytes": int(meta.get("bytes", 0)),
            "duration_seconds": int(meta.get("duration_seconds", 0)),
            "format": meta.get("format", ""),
            "voice": meta.get("voice", ""),
        })
        return 0
    dur = audio.format_itunes_duration(int(meta.get("duration_seconds", 0)))
    status = "already exists at" if result.skipped else "wrote"
    print(f"{result.date}: {status} {result.audio_path} ({meta.get('bytes', 0)} bytes, ~{dur})")
    return 0


def _latest(cfg: config.Config, store: Store, args: argparse.Namespace) -> int:
    brief = store.latest()
    if brief is None:
        print("No brief yet.", file=sys.stderr)
        if args.json:
            _print_json({"ok": False, "error": "No brief yet."})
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
    done = threading.Event()
    httpd = None
    worker: threading.Thread | None = None
    watcher: threading.Thread | None = None
    prev_sigterm = None
    prev_sigint = None
    signals_installed = False

    def _watch_shutdown() -> None:
        stop.wait()
        if not done.is_set() and httpd is not None:
            httpd.shutdown()

    def shutdown(*_: object) -> None:
        stop.set()

    try:
        httpd = server.serve(cfg, store)
        worker = start_scheduler(cfg, store, stop)
        watcher = threading.Thread(target=_watch_shutdown, daemon=True)
        watcher.start()
        prev_sigterm = signal.signal(signal.SIGTERM, shutdown)
        prev_sigint = signal.signal(signal.SIGINT, shutdown)
        signals_installed = True
        if worker:
            logging.info("serving on %s:%d; brief daily at %s %s", cfg.host, cfg.port, cfg.run_at.strftime("%H:%M"), cfg.tz.key)
        else:
            logging.info("serving on %s:%d; BRIEF_MODE=external, so the brief comes from `fetch` and `ingest`", cfg.host, cfg.port)
        httpd.serve_forever()
    finally:
        done.set()
        stop.set()
        if signals_installed:
            signal.signal(signal.SIGTERM, prev_sigterm if prev_sigterm is not None else signal.SIG_DFL)
            signal.signal(signal.SIGINT, prev_sigint if prev_sigint is not None else signal.SIG_DFL)
        if watcher is not None:
            watcher.join(timeout=5)
        if httpd is not None:
            httpd.server_close()
        if worker is not None:
            worker.join(timeout=30)
    return 0


if __name__ == "__main__":
    sys.exit(main())
