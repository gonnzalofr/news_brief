import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import config, external, job, prompt, server
from brief.model import problems
from brief.store import Store
from tests.helpers import art, cfg
from tests.test_job import ANSWER, ARTICLES

TZ = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 11, 22, 7, 0, tzinfo=TZ)  # a Sunday
IDS = [a.id for a in ARTICLES]


def fake_fetch(_sources):
    return list(ARTICLES), ["markets: timed out"]


def recent_fetch(_sources):
    """The same articles, an hour and two old: the CLI runs on the real clock."""
    now = datetime.now(TZ)
    return [replace(a, published=now - timedelta(hours=i + 1), sections=list(a.sections)) for i, a in enumerate(ARTICLES[:2])], []


class ExternalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(self.tmp.name, NTFY_URL="https://ntfy.example/topic", BRIEF_URL="https://brief.example")
        self.store = Store(self.cfg.data_dir)
        self.pushes = []

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, url, token, title, message, **kw):
        self.pushes.append((title, message, kw))
        return True

    def fetch(self, articles=fake_fetch):
        return external.fetch(self.cfg, self.store, now=NOW, fetch=articles, send=self.send)

    def ingest(self, answer, **kw):
        text = answer if isinstance(answer, str) or answer is None else json.dumps(answer)
        return external.ingest(self.cfg, self.store, text, now=NOW, send=self.send, **kw)

    def test_fetch_gives_the_window_items_instructions_and_keeps_them(self):
        out = self.fetch()
        self.assertEqual(out["brief"]["date"], "2026-11-22")
        self.assertTrue(out["brief"]["weekend"])
        self.assertEqual(out["brief"]["window_start"], "2026-11-21T07:00:00+01:00")  # the first brief: 24 hours
        self.assertEqual(out["brief"]["feed_errors"], ["markets: timed out"])
        self.assertEqual([i["id"] for i in out["items"]], IDS[:2])  # the one from the 19th is outside the window
        item = out["items"][0]
        self.assertEqual(set(item), {"id", "source", "access", "via", "headline", "standfirst", "sections", "url", "published"})
        self.assertEqual((item["source"], item["access"]), ("FT", "free"))
        self.assertEqual(out["instructions"]["system"], prompt.SYSTEM)
        self.assertEqual(out["instructions"]["schema"], prompt.SCHEMA)
        self.assertIn("2 items from 1 outlet were published", out["instructions"]["context"])
        pending = json.loads(self.store.pending_path.read_text(encoding="utf-8"))
        self.assertEqual(pending["items"], out["items"])
        self.assertEqual(self.pushes, [])

    def test_ingest_records_the_unlocked_ids_it_was_fetched_with(self):
        pick = art(9, "An FT Edit pick", 5, day=20, access="unlocked", via="FT Edit")
        out = self.fetch(lambda _: ([*ARTICLES, pick], []))
        self.assertEqual(out["brief"]["unlocked"], [pick.id])
        self.assertIn(pick.id, [i["id"] for i in out["items"]])
        self.assertNotIn("unlocked_seen", self.store.state())  # not until the brief goes out
        self.ingest(None, fallback=True)
        self.assertEqual(self.store.state()["unlocked_seen"], [pick.id])

    def test_fetch_with_every_feed_failing_raises_and_pushes(self):
        with self.assertRaises(job.NoFeeds):
            self.fetch(lambda _: ([], ["world: down"]))
        self.assertEqual(self.pushes[0][0], "Morning brief failed")
        self.assertFalse(self.store.pending_path.exists())

    def test_ingest_publishes_a_valid_answer_and_clears_pending(self):
        self.fetch()
        brief, pushed = self.ingest(ANSWER, writer="claude")
        self.assertTrue(pushed)
        self.assertEqual(brief.writer, "claude")
        self.assertEqual([s.id for s in brief.stories], IDS[:2])
        self.assertEqual(brief.failures, ["feed markets: timed out"])
        self.assertEqual(self.store.load("2026-11-22"), brief)
        self.assertEqual(self.store.state()["last_success"], "2026-11-22T07:00:00+01:00")  # so /readyz is ready
        self.assertFalse(self.store.pending_path.exists())
        self.assertIn("• Talks <b>stall</b>", self.pushes[0][1])

    def test_ingest_takes_a_fenced_answer_a_date_and_a_default_writer(self):
        self.fetch()
        brief, pushed = self.ingest("```json\n" + json.dumps(ANSWER) + "\n```", day="2026-11-23", push=False)
        self.assertFalse(pushed)
        self.assertEqual((brief.date, brief.writer), ("2026-11-23", external.DEFAULT_WRITER))
        self.assertEqual(self.pushes, [])

    def test_ingest_rejects_an_invalid_answer_saying_why_and_keeps_pending(self):
        self.fetch()
        bad = json.loads(json.dumps(ANSWER))
        bad["stories"][0]["weight"] = 7
        bad["stories"][1]["id"] = "made-up"
        del bad["stories"][1]["summary"]
        bad["lines"] = [{"id": IDS[0], "text": "again"}]
        with self.assertRaises(external.Invalid) as ctx:
            self.ingest(bad)
        found = ctx.exception.problems
        self.assertIn("stories[0].weight must be one of 2, 3, 4, 5, not 7", found)
        self.assertIn("stories[1] has no 'summary'", found)
        self.assertIn("stories[1].id 'made-up' is not the id of any item", found)
        self.assertTrue(any(p.startswith("lines[0].id") and "already used at stories[0].id" in p for p in found))
        self.assertTrue(self.store.pending_path.exists())
        self.assertEqual(self.store.dates(), [])
        self.assertEqual(self.pushes, [])

    def test_ingest_rejects_text_that_is_not_json(self):
        self.fetch()
        for text, expect in (("{stories:", "not valid JSON"), ("", "empty"), ("[]", "JSON object")):
            with self.assertRaises(external.Invalid) as ctx:
                self.ingest(text)
            self.assertIn(expect, ctx.exception.problems[0])

    def test_ingest_without_a_fetch_fails_clearly(self):
        with self.assertRaises(external.NoPending) as ctx:
            self.ingest(ANSWER)
        self.assertIn("run `python -m brief fetch` first", str(ctx.exception))

    def test_ingest_fallback_sends_the_ft_headlines(self):
        self.fetch()
        brief, _ = self.ingest(None, writer="claude", fallback=True)
        self.assertEqual(brief.writer, "")
        self.assertEqual([s.headline for s in brief.stories], ["Talks stall", "Oil falls"])
        self.assertIn("No model could write it", self.pushes[0][1])
        self.assertFalse(self.store.pending_path.exists())

    def test_the_next_fetch_starts_where_the_ingested_brief_ended(self):
        self.fetch()
        self.ingest(ANSWER)
        out = external.fetch(self.cfg, self.store, now=NOW.replace(day=23), fetch=fake_fetch, send=self.send)
        self.assertEqual(out["brief"]["window_start"], "2026-11-22T07:00:00+01:00")

    def test_fetch_includes_unique_fetch_id_and_ingest_enforces_it(self):
        first = self.fetch()
        second = self.fetch()
        fid1, fid2 = first["fetch_id"], second["fetch_id"]
        self.assertEqual(len(fid1), 12)
        self.assertEqual(fid1, first["brief"]["fetch_id"])
        self.assertNotEqual(fid1, fid2)
        pending = json.loads(self.store.pending_path.read_text(encoding="utf-8"))
        self.assertEqual((pending["fetch_id"], pending["brief"]["fetch_id"]), (fid2, fid2))

        with self.assertRaises(external.Invalid) as ctx:
            self.ingest(ANSWER, fetch_id=fid1)
        self.assertIn("fetch_id mismatch", ctx.exception.problems[0])
        self.assertTrue(self.store.pending_path.exists())
        self.assertEqual(self.store.dates(), [])
        self.assertEqual(self.pushes, [])

        with self.assertRaises(external.Invalid):
            self.ingest(None, fallback=True, fetch_id=fid1)
        self.assertTrue(self.store.pending_path.exists())

        brief, pushed = self.ingest(ANSWER, fetch_id=fid2)
        self.assertTrue(pushed)
        self.assertEqual(brief.date, "2026-11-22")

    def test_fetch_skip_if_today(self):
        calls = []

        def tracked(_sources):
            calls.append(1)
            return fake_fetch(_sources)

        out = external.fetch(self.cfg, self.store, now=NOW, fetch=tracked, send=self.send, skip_if_today=True)
        self.assertNotIn("skipped", out)
        self.assertEqual(len(calls), 1)
        self.ingest(ANSWER)
        state_before = self.store.state()

        skipped = external.fetch(self.cfg, self.store, now=NOW, fetch=tracked, send=self.send, skip_if_today=True)
        self.assertEqual(skipped, {"skipped": True, "date": "2026-11-22"})
        self.assertEqual(len(calls), 1)  # feeds were not fetched again
        self.assertFalse(self.store.pending_path.exists())
        self.assertEqual(self.store.state(), state_before)

        tomorrow = external.fetch(self.cfg, self.store, now=NOW + timedelta(days=1), fetch=tracked, send=self.send, skip_if_today=True)
        self.assertNotIn("skipped", tomorrow)
        self.assertEqual(len(calls), 2)

    def test_ingest_dry_run_validates_without_writing_or_pushing(self):
        out = self.fetch()
        state_before = self.store.state()
        brief, pushed = self.ingest(ANSWER, writer="claude", fetch_id=out["fetch_id"], dry_run=True)
        self.assertFalse(pushed)
        self.assertEqual((brief.date, brief.writer, len(brief.stories)), ("2026-11-22", "claude", 2))
        self.assertEqual(self.store.dates(), [])
        self.assertEqual(self.store.state(), state_before)
        self.assertTrue(self.store.pending_path.exists())
        self.assertEqual(self.pushes, [])

        bad = json.loads(json.dumps(ANSWER))
        bad["stories"][0]["weight"] = 9
        with self.assertRaises(external.Invalid):
            self.ingest(bad, dry_run=True)
        self.assertTrue(self.store.pending_path.exists())

        # The real ingest still works with the preserved pending.json.
        real, pushed = self.ingest(ANSWER, writer="claude", fetch_id=out["fetch_id"])
        self.assertTrue(pushed)
        self.assertEqual(self.store.load("2026-11-22"), real)

    def test_all_paywalled_external_fetch_and_ingest_fast_path(self):
        shut = [art(1, "Paywalled 1", 18, access="paywalled"), art(2, "Paywalled 2", 8, access="paywalled")]
        out = self.fetch(lambda _: (shut, []))
        self.assertIn("--fallback", out["instructions"]["how"])
        # Even without fallback=True or valid JSON, ingest publishes empty "Nothing new" brief cleanly.
        brief, pushed = self.ingest(None)
        self.assertTrue(pushed)
        self.assertEqual(brief.stories, [])
        self.assertEqual(brief.writer, "")
        self.assertEqual(brief.failures, [])
        self.assertFalse(self.store.pending_path.exists())

    def test_ingest_clears_pending_before_push_and_preserves_newer_fetch_id(self):
        out = self.fetch()
        pending_during_push = []

        def spy_send(url, token, title, message, **kw):
            pending_during_push.append(self.store.pending_path.exists())
            self.pushes.append((title, message, kw))
            return True

        brief, pushed = external.ingest(self.cfg, self.store, json.dumps(ANSWER), now=NOW, send=spy_send, fetch_id=out["fetch_id"])
        self.assertTrue(pushed)
        self.assertEqual(pending_during_push, [False])
        self.assertEqual(self.store.load("2026-11-22"), brief)

        # If a newer fetch overwrote pending.json before clear runs, compare-and-delete keeps the newer pending.json.
        out1 = self.fetch()
        newer_pending = {
            "version": external.PENDING_VERSION,
            "fetch_id": "newerfetch99",
            "brief": {**out1["brief"], "fetch_id": "newerfetch99"},
            "items": out1["items"],
        }
        self.store.save_pending(newer_pending)
        external._clear_pending_if_matching(self.store, out1["fetch_id"])
        self.assertTrue(self.store.pending_path.exists())
        self.assertEqual(self.store.load_pending()["fetch_id"], "newerfetch99")

    def test_concurrent_ingest_cannot_double_publish(self):
        self.fetch()
        results = []
        errors = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            try:
                results.append(self.ingest(ANSWER, writer="agent"))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], external.NoPending)

    def test_load_pending_wraps_malformed_structure_into_no_pending(self):
        for bad in (
            {"version": external.PENDING_VERSION},
            {"version": external.PENDING_VERSION, "brief": "not-a-dict", "items": []},
            {"version": external.PENDING_VERSION, "brief": {}, "items": "not-a-list"},
            {"version": external.PENDING_VERSION, "brief": {}, "items": [{"id": "missing-keys"}]},
            {"version": external.PENDING_VERSION, "brief": {"date": "2026-11-22"}, "items": []},
            {"version": external.PENDING_VERSION, "brief": {"date": 123, "window_start": "a", "window_end": "b"}, "items": []},
            {"version": external.PENDING_VERSION, "brief": {"date": "2026-11-22", "window_start": "", "window_end": "b"}, "items": []},
        ):
            with self.subTest(bad=bad):
                self.store.save_pending(bad)
                with self.assertRaises(external.NoPending):
                    external.load_pending(self.store)

    def test_parse_accepts_fence_with_digits_hyphens_and_trailing_spaces(self):
        for fence in ("```json5   \n", "```json-ld \t\n", "```JSON2\r\n"):
            text = fence + json.dumps(ANSWER) + "\n```"
            self.assertEqual(external.parse(text), ANSWER)


class ProblemsTest(unittest.TestCase):
    def test_an_answer_that_follows_the_rules_has_none(self):
        self.assertEqual(problems(ANSWER, ARTICLES), [])

    def test_lists_shape_and_rule_problems(self):
        answer = {"stories": [], "lines": "none", "extra": 1}
        found = problems(answer, ARTICLES)
        self.assertIn("unknown top-level key 'extra': the answer has only stories, lines and reads", found)
        self.assertIn("lines must be a list, not a string", found)
        self.assertIn("'reads' is missing: use [] when there are none", found)
        self.assertIn("stories is empty: a brief needs at least one story", found)

    def test_topics_also_and_reads(self):
        story = {**ANSWER["stories"][0], "topics": [], "also": [IDS[0]], "headline": " "}
        reads = [{"id": i, "note": "n"} for i in IDS[1:]] + [{"id": "x", "note": "n"}] * 5
        found = problems({"stories": [story], "lines": [], "reads": reads}, ARTICLES)
        self.assertIn("stories[0].topics must hold one to three topics, not 0", found)
        self.assertIn("stories[0].headline is empty", found)
        self.assertTrue(any(p.startswith("stories[0].also[0]") and "already used" in p for p in found))
        self.assertIn("reads holds 7 items; at most 6", found)


class CliTest(unittest.TestCase):
    """The commands as the agent runs them, through `python -m brief`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"DATA_DIR": self.tmp.name, "TZ": "Europe/Amsterdam", "NTFY_URL": "", "BRIEF_URL": "https://brief.example"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.feeds = mock.patch("brief.feeds.fetch", recent_fetch)
        self.feeds.start()

    def tearDown(self):
        self.feeds.stop()
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_fetch_ingest_latest(self):
        code, out, _ = self.run_cli("fetch")
        self.assertEqual(code, 0)
        items = json.loads(out)["items"]
        self.assertEqual(len(items), 2)

        answer = {"stories": [{"id": items[0]["id"], "source": "FT", "also": [], "headline": "Talks stall", "summary": "They stalled.",
                               "weight": 4, "topics": ["Energy"], "place": "Antalya"}], "lines": [], "reads": []}
        code, out, _ = self.run_cli("ingest", "--model", "antigravity", stdin=json.dumps(answer))
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual((summary["ok"], summary["stories"], summary["writer"]), (True, 1, "antigravity"))
        self.assertEqual(summary["top_headlines"], ["Talks stall"])
        self.assertFalse(summary["pushed"])  # no NTFY_URL

        code, out, _ = self.run_cli("latest", "--json")
        self.assertEqual(code, 0)
        latest = json.loads(out)
        self.assertEqual(latest["lead"]["headline"], "Talks stall")
        self.assertEqual(latest["lead"]["summary"], "They stalled.")
        self.assertEqual(latest["page"], f"https://brief.example/{latest['date']}")

    def test_fetch_to_a_file_and_ingest_from_one(self):
        path = Path(self.tmp.name) / "fetch.json"
        code, out, _ = self.run_cli("fetch", "--output", str(path))
        self.assertEqual((code, out), (0, ""))
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        answer = Path(self.tmp.name) / "answer.json"
        answer.write_text(json.dumps({"stories": [{"id": items[1]["id"], "source": "FT", "also": [], "headline": "Oil falls", "summary": "It fell.",
                                                   "weight": 2, "topics": ["Oil"], "place": ""}], "lines": [], "reads": []}))
        code, out, _ = self.run_cli("ingest", "--input", str(answer), "--date", "2026-11-22", "--no-push")
        self.assertEqual((code, json.loads(out)["date"]), (0, "2026-11-22"))

    def test_invalid_answer_exits_non_zero_with_the_problems(self):
        self.run_cli("fetch")
        code, out, err = self.run_cli("ingest", stdin=json.dumps({"stories": [{"id": "nope"}], "lines": [], "reads": []}))
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("- stories[0].id 'nope' is not the id of any item", err)
        self.assertIn("run ingest again", err)
        self.assertTrue((Path(self.tmp.name) / "pending.json").exists())

    def test_ingest_without_pending_and_latest_without_a_brief_fail(self):
        code, _, err = self.run_cli("ingest", stdin="{}")
        self.assertEqual(code, 1)
        self.assertIn("pending.json", err)
        self.assertEqual(self.run_cli("latest", "--json")[0], 1)

    def test_fallback_needs_no_answer(self):
        self.run_cli("fetch")
        code, out, _ = self.run_cli("ingest", "--fallback")
        self.assertEqual((code, json.loads(out)["writer"]), (0, ""))

    def test_cli_fetch_id_mismatch_exits_2_and_preserves_pending(self):
        _, out1, _ = self.run_cli("fetch")
        fid1 = json.loads(out1)["fetch_id"]
        _, out2, _ = self.run_cli("fetch")
        data2 = json.loads(out2)
        fid2 = data2["fetch_id"]
        self.assertNotEqual(fid1, fid2)

        code, out, err = self.run_cli("ingest", "--fetch-id", fid1)
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("fetch_id mismatch", err)
        self.assertEqual(json.loads((Path(self.tmp.name) / "pending.json").read_text(encoding="utf-8"))["fetch_id"], fid2)

        answer = {"stories": [{"id": data2["items"][0]["id"], "source": "FT", "also": [], "headline": "Talks stall",
                               "summary": "They stalled.", "weight": 4, "topics": ["Energy"], "place": "Antalya"}],
                  "lines": [], "reads": []}
        code, out, _ = self.run_cli("ingest", "--fetch-id", fid2, "--model", "antigravity", stdin=json.dumps(answer))
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])

    def test_cli_fetch_skip_if_today(self):
        self.run_cli("fetch")
        self.run_cli("ingest", "--fallback")
        with mock.patch("brief.feeds.fetch", side_effect=AssertionError("should not fetch")):
            code, out, _ = self.run_cli("fetch", "--skip-if-today")
        self.assertEqual(code, 0)
        body = json.loads(out)
        self.assertTrue(body["skipped"])
        self.assertEqual(body["date"], datetime.now(TZ).date().isoformat())
        self.assertFalse((Path(self.tmp.name) / "pending.json").exists())

    def test_cli_ingest_dry_run(self):
        _, out, _ = self.run_cli("fetch")
        items = json.loads(out)["items"]
        answer = {"stories": [{"id": items[0]["id"], "source": "FT", "also": [], "headline": "Talks stall",
                               "summary": "They stalled.", "weight": 4, "topics": ["Energy"], "place": ""}],
                  "lines": [], "reads": []}
        code, out, _ = self.run_cli("ingest", "--dry-run", "--model", "antigravity", stdin=json.dumps(answer))
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual((summary["ok"], summary["dry_run"], summary["pushed"], summary["stories"]), (True, True, False, 1))
        self.assertEqual(list((Path(self.tmp.name) / "briefs").glob("*.json")), [])
        self.assertTrue((Path(self.tmp.name) / "pending.json").exists())

    def test_version_and_sample_work_without_valid_config(self):
        expected = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        broken_env = {"BRIEF_MODE": "broken", "NTFY_URL": "https://ntfy.sh", "SOURCES_FILE": "/nonexistent/sources.toml", "PORT": "nope"}
        with mock.patch.dict(os.environ, broken_env):
            code, out, _ = self.run_cli("--version")
            self.assertEqual((code, out.strip()), (0, expected))

            sample_out = Path(self.tmp.name) / "offline-sample.html"
            code, out, _ = self.run_cli("sample", "--out", str(sample_out))
            self.assertEqual(code, 0)
            self.assertIn("Morning Brief", sample_out.read_text(encoding="utf-8"))

    def test_check_sources_reports_counts_and_ft_edit_rate_without_mutating_state(self):
        mixed = [
            art(1, "FT Edit pick", 12, source="FT", access="unlocked", via="FT Edit"),
            art(2, "FT paywalled", 11, source="FT", access="paywalled"),
            art(3, "BBC report", 10, source="BBC", access="free"),
        ]
        with mock.patch("brief.feeds.fetch", return_value=(mixed, [])):
            code, out, _ = self.run_cli("check-sources")
        self.assertEqual(code, 0)
        self.assertIn("FT: 2 items (1 FT Edit / 1 paywalled, 50.0% FT Edit match rate)", out)
        self.assertIn("BBC: 1 items", out)
        self.assertIn("Total: 3 items", out)
        self.assertFalse((Path(self.tmp.name) / "pending.json").exists())
        self.assertFalse((Path(self.tmp.name) / "state.json").exists())

        with mock.patch("brief.feeds.fetch", return_value=(mixed, ["FT markets: timed out"])):
            code, out, _ = self.run_cli("check-sources", "--json")
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        ft = next(o for o in report["outlets"] if o["name"] == "FT")
        self.assertEqual((ft["items"], ft["unlocked"], ft["paywalled"], ft["unlocked_match_rate"]), (2, 1, 1, 0.5))
        self.assertEqual(ft["errors"], ["FT markets: timed out"])
        self.assertFalse((Path(self.tmp.name) / "pending.json").exists())
        self.assertFalse((Path(self.tmp.name) / "state.json").exists())

    def test_export_markdown(self):
        self.assertEqual(self.run_cli("export", "--markdown")[0], 1)
        now = datetime.now(TZ)
        items = [
            art(1, "Talks stall", 12, source="BBC", access="free"),
            art(2, "Oil falls", 11, source="FT", access="unlocked", via="FT Edit"),
            art(3, "Court ruling", 10, source="Guardian", access="free"),
            art(4, "Weekend essay", 9, source="Guardian", access="free"),
        ]
        items = [replace(a, published=now - timedelta(hours=i + 1)) for i, a in enumerate(items)]
        with mock.patch("brief.feeds.fetch", return_value=(items, [])):
            self.run_cli("fetch")
        answer = {
            "stories": [{
                "id": items[0].id, "source": "BBC", "also": [items[1].id],
                "headline": "Talks stall in Geneva", "summary": "Diplomats adjourned without a deal.",
                "weight": 5, "topics": ["US politics", "Energy"], "place": "Geneva",
            }],
            "lines": [{"id": items[2].id, "source": "Guardian", "text": "The court upheld the fine."}],
            "reads": [{"id": items[3].id, "source": "Guardian", "note": "A look at Europe's grid."}],
        }
        code, _, _ = self.run_cli("ingest", "--model", "claude", "--date", "2026-11-22", stdin=json.dumps(answer))
        self.assertEqual(code, 0)

        code, md, _ = self.run_cli("export", "--date", "2026-11-22", "--markdown")
        self.assertEqual(code, 0)
        self.assertTrue(md.startswith("---\n"))
        self.assertIn("date: 2026-11-22\n", md)
        self.assertIn('writer: "claude"\n', md)
        self.assertIn("  - news-brief\n", md)
        self.assertIn("  - us-politics\n", md)
        self.assertIn("  - energy\n", md)
        self.assertIn('url: "https://brief.example/2026-11-22"\n', md)
        self.assertIn("# Morning Brief — Sun 22 Nov 2026", md)
        self.assertIn(f"### 1. [Talks stall in Geneva]({items[0].url}) — BBC", md)
        self.assertIn("*Weight 5/5 · Geneva · US politics, Energy ·", md)
        self.assertIn(f"*Also reported by* [FT Edit]({items[1].url})", md)
        self.assertIn("## Also", md)
        self.assertIn(f"- The court upheld the fine. ([Guardian]({items[2].url}))", md)
        self.assertIn("## For the weekend", md)
        self.assertIn(f"- **[Weekend essay]({items[3].url})** (Guardian) — A look at Europe's grid.", md)

        # Latest without --date matches the same brief; missing date exits 1.
        code_latest, md_latest, _ = self.run_cli("export", "--markdown")
        self.assertEqual((code_latest, md_latest), (0, md))
        self.assertEqual(self.run_cli("export", "--date", "2020-01-01", "--markdown")[0], 1)

    def test_serve_closes_server_cleanly(self):
        fake_httpd = mock.Mock()
        c = cfg(self.tmp.name, BRIEF_MODE="external")
        with mock.patch("brief.server.serve", return_value=fake_httpd), mock.patch("signal.signal"):
            code = cli._serve(c, Store(c.data_dir))
        self.assertEqual(code, 0)
        fake_httpd.serve_forever.assert_called_once()
        fake_httpd.server_close.assert_called_once()


class ModeTest(unittest.TestCase):
    def test_external_mode_starts_no_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, BRIEF_MODE="external")
            self.assertEqual(c.mode, "external")
            self.assertIsNone(cli.start_scheduler(c, Store(c.data_dir), threading.Event()))
            stop = threading.Event()
            stop.set()  # the loop sees it at once and ends
            with mock.patch("brief.scheduler.due_now", return_value=False):
                worker = cli.start_scheduler(cfg(tmp), Store(c.data_dir), stop)
                self.assertIsNotNone(worker)
                worker.join(2)
                self.assertFalse(worker.is_alive())

    def test_mode_is_internal_unless_set_and_checked(self):
        self.assertEqual(cfg().mode, "internal")
        with self.assertRaises(config.ConfigError):
            cfg(BRIEF_MODE="sometimes")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(self.tmp.name, HOST="127.0.0.1", PORT="0", BRIEF_MODE="external")
        self.store = Store(self.cfg.data_dir)
        self.httpd = server.serve(self.cfg, self.store)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-Type"), resp.read()
        finally:
            conn.close()

    def test_latest_json_readyz_and_pages(self):
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            self.assertEqual(self.get("/api/latest.json")[0], 404)
            self.assertEqual(self.get("/readyz")[0], 503)
            self.assertEqual(self.get("/archive")[0], 200)
        external.fetch(self.cfg, self.store, now=datetime.now(TZ), fetch=lambda _: ([a for a in ARTICLES], []), push=False)
        # The articles are from 21 Nov, so the window may hold none: the brief goes out either way.
        external.ingest(self.cfg, self.store, json.dumps(ANSWER), push=False, fallback=True)
        status, ctype, body = self.get("/api/latest.json")
        self.assertEqual((status, ctype), (200, "application/json"))
        self.assertIn("top_headlines", json.loads(body))
        self.assertEqual(self.get("/readyz")[0], 200)
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.get("/archive")[0], 200)

    def test_the_icon_is_served(self):
        for path, ctype, start in (("/favicon.svg", "image/svg+xml", b"<svg"), ("/favicon.ico", "image/x-icon", b"\x00\x00\x01\x00"),
                                   ("/favicon-32.png", "image/png", b"\x89PNG"), ("/apple-touch-icon.png", "image/png", b"\x89PNG"),
                                   ("/icon-192.png", "image/png", b"\x89PNG")):
            status, got, body = self.get(path)
            self.assertEqual((status, got, body[:len(start)]), (200, ctype, start), path)


if __name__ == "__main__":
    unittest.main()
