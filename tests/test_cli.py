from __future__ import annotations

import io
import json
import os
import signal
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import audio, export
from brief.model import Brief, Line, Read, Story
from brief.saved import SavedStore
from brief.store import Store
from tests.helpers import art, cfg

TZ = ZoneInfo("Europe/Amsterdam")


def _sample_brief(day: str = "2026-11-22", failures: list[str] | None = None) -> Brief:
    return Brief(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=42,
        stories=[
            Story(
                id="s-1",
                url="https://www.bbc.co.uk/news/world-1",
                headline="EU grid overhaul accelerates",
                summary="Ministers agreed faster permitting for interconnectors.",
                weight=5,
                topics=["Energy", "Culiacán"],
                place="Brussels",
                published=f"{day}T05:30:00+00:00",
                also=[],
                source="BBC",
                access="free",
            )
        ],
        lines=[
            Line(
                "l-1",
                "https://www.dw.com/en/line-1",
                "Ports report smoother traffic.",
                f"{day}T03:00:00+00:00",
                source="DW",
                access="free",
            )
        ],
        reads=[
            Read(
                "r-1",
                "https://www.theguardian.com/long-read/1",
                "Subsea cables explained",
                "Long read on grid links.",
                f"{day}T02:00:00+00:00",
                source="Guardian",
                access="free",
            )
        ],
        writer="claude-opus-5-5 (Claude)",
        failures=list(failures or []),
    )


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.base_env = {
            "DATA_DIR": str(self.data_dir),
            "TZ": "Europe/Amsterdam",
            "NTFY_URL": "",
            "BRIEF_URL": "https://brief.example",
            "BRIEF_MODE": "external",
            "TTS_URL": "",
        }
        self.store = Store(self.data_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv: str, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
        env = dict(self.base_env)
        if env_extra:
            env.update(env_extra)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_module_docstring_lists_all_subcommands(self):
        doc = cli.__doc__ or ""
        for cmd in (
            "serve",
            "run",
            "fetch",
            "ingest",
            "latest",
            "check-sources",
            "export",
            "saved",
            "audio",
            "fetch-weekly",
            "ingest-weekly",
            "sample",
        ):
            self.assertIn(cmd, doc)

    def test_version_flag(self):
        expected = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        code, out, err = self.run_cli("--version", env_extra={"BRIEF_MODE": "invalid"})
        self.assertEqual((code, out.strip(), err), (0, expected, ""))

    def test_config_error_exits_1_cleanly_without_traceback(self):
        code, out, err = self.run_cli("latest", env_extra={"BRIEF_MODE": "broken"})
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("BRIEF_MODE", err)
        self.assertNotIn("Traceback", err)

        code2, _, err2 = self.run_cli("latest", env_extra={"PORT": "not-a-port"})
        self.assertEqual(code2, 1)
        self.assertIn("PORT", err2)
        self.assertNotIn("Traceback", err2)

    def test_saved_flag_ordering_and_add_metadata_preservation(self):
        saved_store = SavedStore(self.data_dir)
        saved_store.add({
            "url": "https://example.com/story",
            "headline": "Original headline",
            "summary": "Original summary",
            "source": "FT",
            "via": "FT Edit",
            "kind": "read",
            "topics": ["Energy"],
        })

        # `saved --json list` must preserve --json from parent parser
        code, out, err = self.run_cli("saved", "--json", "list")
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["counts"]["active"], 1)

        # Re-adding URL without optional flags keeps stored metadata intact
        code, out, err = self.run_cli(
            "saved", "--json", "add", "https://example.com/story", "--headline", "Updated headline"
        )
        self.assertEqual((code, err), (0, ""))
        updated = json.loads(out)["item"]
        self.assertEqual(updated["headline"], "Updated headline")
        self.assertEqual(updated["summary"], "Original summary")
        self.assertEqual(updated["via"], "FT Edit")
        self.assertEqual(updated["kind"], "read")
        self.assertEqual(updated["topics"], ["Energy"])

    def test_export_flag_conflicts_and_unified_markdown_output(self):
        brief = _sample_brief("2026-11-22")
        self.store.save(brief)
        vault_dir = Path(self.tmp.name) / "vault"

        # --markdown and --obsidian are mutually exclusive (exit 2)
        code, _, err = self.run_cli("export", "--markdown", "--obsidian", str(vault_dir))
        self.assertEqual(code, 2)
        self.assertIn("not allowed with", err)

        # --saved-only without --obsidian is rejected (exit 2)
        code, _, err = self.run_cli("export", "--saved-only")
        self.assertEqual(code, 2)
        self.assertIn("--obsidian", err)

        code, _, err = self.run_cli("export", "--markdown", "--saved-only")
        self.assertEqual(code, 2)
        self.assertIn("--obsidian", err)

        # Empty/blank --obsidian is rejected with exit 2
        code, _, err = self.run_cli("export", "--obsidian", "")
        self.assertEqual(code, 2)
        self.assertIn("--obsidian", err)
        code, _, err = self.run_cli("export", "--obsidian", "   ")
        self.assertEqual(code, 2)
        self.assertIn("--obsidian", err)

        # Unified output matches brief.export.format_brief_markdown identically
        code, md, err = self.run_cli("export", "--markdown")
        self.assertEqual((code, err), (0, ""))
        expected = export.format_brief_markdown(brief, TZ, "https://brief.example")
        self.assertEqual(md, expected)
        self.assertEqual(cli.format_markdown(brief, TZ, "https://brief.example"), expected)
        self.assertIn("type: reference\n", md)
        self.assertIn("topic: [energy, culiacan]\n", md)

    def test_audio_date_flag_conflict_json_and_oserror(self):
        self.store.save(_sample_brief("2026-11-21"))
        self.store.save(_sample_brief("2026-11-22"))

        # --date YYYY-MM-DD works with --script-only and --json
        code, out, err = self.run_cli("audio", "--date", "2026-11-21", "--script-only", "--json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["date"], "2026-11-21")
        self.assertIn("Saturday, 21 November", payload["script"])
        self.assertGreater(payload["words"], 0)

        # Positional date and matching --date works
        code, out, _ = self.run_cli("audio", "2026-11-22", "--date", "2026-11-22", "--script-only")
        self.assertEqual(code, 0)
        self.assertIn("Sunday, 22 November", out)

        # Conflicting positional date and --date rejected with exit 2
        code, _, err = self.run_cli("audio", "2026-11-22", "--date", "2026-11-21", "--script-only")
        self.assertEqual(code, 2)
        self.assertIn("date", err.lower())

        # Synthesis --json output
        fake_result = audio.AudioResult(
            date="2026-11-22",
            script="Hello world",
            audio_path=self.data_dir / "audio" / "2026-11-22.mp3",
            meta_path=self.data_dir / "audio" / "2026-11-22.json",
            meta={"bytes": 1234, "duration_seconds": 95, "format": "mp3", "voice": "alloy"},
            skipped=False,
        )
        with mock.patch("brief.audio.generate_audio", return_value=fake_result):
            code, out, err = self.run_cli("audio", "--date", "2026-11-22", "--json")
        self.assertEqual((code, err), (0, ""))
        synth = json.loads(out)
        self.assertTrue(synth["ok"])
        self.assertEqual(synth["date"], "2026-11-22")
        self.assertEqual(synth["bytes"], 1234)
        self.assertEqual(synth["duration_seconds"], 95)
        self.assertFalse(synth["skipped"])

        # Missing brief with --json emits JSON error + stderr + exit 1
        code, out, err = self.run_cli("audio", "--date", "2020-01-01", "--json")
        self.assertEqual(code, 1)
        self.assertIn("No brief for 2020-01-01", err)
        self.assertFalse(json.loads(out)["ok"])

        # OSError during audio write is caught cleanly (no traceback)
        with mock.patch("brief.audio.generate_audio", side_effect=OSError("disk full")):
            code, out, err = self.run_cli("audio", "--date", "2026-11-22", "--json")
        self.assertEqual(code, 1)
        self.assertIn("disk full", err)
        self.assertFalse(json.loads(out)["ok"])

    def test_latest_json_empty_emits_json_and_stderr_and_exits_1(self):
        code, out, err = self.run_cli("latest", "--json")
        self.assertEqual(code, 1)
        self.assertIn("No brief yet.", err)
        self.assertEqual(json.loads(out), {"ok": False, "error": "No brief yet."})

    def test_run_sends_failure_lines_to_stderr(self):
        brief = _sample_brief("2026-11-22", failures=["FT markets: timed out"])
        with mock.patch("brief.job.run", return_value=brief):
            code, out, err = self.run_cli("run", "--no-push")
        self.assertEqual(code, 0)
        self.assertIn("2026-11-22: 1 stories", out)
        self.assertNotIn("failed:", out)
        self.assertIn("failed: FT markets: timed out", err)

    def test_fetch_output_oserror_exits_1_cleanly(self):
        items = [art(1, "Headline", 1, source="BBC", access="free")]
        bad_out = Path(self.tmp.name) / "nonexistent-dir" / "fetch.json"
        with mock.patch("brief.feeds.fetch", return_value=(items, [])):
            code, out, err = self.run_cli("fetch", "--output", str(bad_out))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(str(bad_out), err)
        self.assertNotIn("Traceback", err)

    def test_check_sources_text_and_json(self):
        items = [
            art(1, "FT Edit story", 1, source="FT", access="unlocked", via="FT Edit"),
            art(2, "BBC story", 2, source="BBC", access="free"),
        ]
        with mock.patch("brief.feeds.fetch", return_value=(items, [])):
            code, out, err = self.run_cli("check-sources", "--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertEqual(report["total_items"], 2)

        with mock.patch("brief.feeds.fetch", return_value=(items, ["BBC world: 503"])):
            code, out, _ = self.run_cli("check-sources")
        self.assertEqual(code, 1)
        self.assertIn("error: BBC world: 503", out)

    def test_serve_uses_shutdown_watcher_thread_and_joins_scheduler_worker(self):
        c = cfg(self.tmp.name, BRIEF_MODE="internal")
        store = Store(c.data_dir)
        handlers: dict[int, object] = {}
        serve_started = threading.Event()
        shutdown_called = threading.Event()
        fake_worker = mock.Mock()

        class FakeHttpd:
            def serve_forever(self) -> None:
                serve_started.set()
                shutdown_called.wait(timeout=5)

            def shutdown(self) -> None:
                shutdown_called.set()

            def server_close(self) -> None:
                pass

        fake_httpd = FakeHttpd()
        fake_httpd.server_close = mock.Mock()  # type: ignore[method-assign]

        def record_signal(sig: int, fn: object) -> None:
            handlers[sig] = fn

        result: list[int] = []
        with (
            mock.patch("brief.server.serve", return_value=fake_httpd),
            mock.patch("signal.signal", side_effect=record_signal),
            mock.patch("brief.__main__.start_scheduler", return_value=fake_worker),
        ):
            t = threading.Thread(target=lambda: result.append(cli._serve(c, store)), daemon=True)
            t.start()
            self.assertTrue(serve_started.wait(timeout=5))
            sigterm_handler = handlers[signal.SIGTERM]
            # Calling the signal handler must NOT spawn any new thread!
            with mock.patch("threading.Thread", side_effect=AssertionError("must not spawn thread in signal handler")):
                sigterm_handler(signal.SIGTERM, None)
            t.join(timeout=5)

        self.assertEqual(result, [0])
        self.assertTrue(shutdown_called.is_set())
        fake_httpd.server_close.assert_called_once()
        fake_worker.join.assert_called_once_with(timeout=30)

    def test_sample_separates_read_and_write_oserror_messages(self):
        with mock.patch.object(cli, "SAMPLE", Path(self.tmp.name) / "missing-sample.json"):
            code, _, err = self.run_cli("sample", "--out", str(Path(self.tmp.name) / "out.html"))
        self.assertEqual(code, 1)
        self.assertIn("Can't read", err)

        bad_dest = Path(self.tmp.name) / "no-such-dir" / "out.html"
        code, _, err = self.run_cli("sample", "--out", str(bad_dest))
        self.assertEqual(code, 1)
        self.assertIn("Can't write", err)

    def test_serve_closes_httpd_if_start_scheduler_fails_and_restores_signals(self):
        c = cfg(self.tmp.name, BRIEF_MODE="internal")
        store = Store(c.data_dir)
        fake_httpd = mock.Mock()
        with (
            mock.patch("brief.server.serve", return_value=fake_httpd),
            mock.patch("brief.__main__.start_scheduler", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(RuntimeError):
                cli._serve(c, store)
        fake_httpd.server_close.assert_called_once()

        # Restores previous signal handlers on clean exit
        sig_calls: list[tuple[int, object]] = []
        fake_httpd2 = mock.Mock()
        prev_handler = object()

        def fake_signal(sig: int, fn: object) -> object:
            sig_calls.append((sig, fn))
            return prev_handler

        with (
            mock.patch("brief.server.serve", return_value=fake_httpd2),
            mock.patch("brief.__main__.start_scheduler", return_value=None),
            mock.patch("signal.signal", side_effect=fake_signal),
        ):
            self.assertEqual(cli._serve(c, store), 0)
        # First two calls install shutdown; last two restore prev_handler
        self.assertEqual(len(sig_calls), 4)
        self.assertEqual(sig_calls[2], (signal.SIGTERM, prev_handler))
        self.assertEqual(sig_calls[3], (signal.SIGINT, prev_handler))


if __name__ == "__main__":
    unittest.main()
