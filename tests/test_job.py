import json
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from brief import feeds, job, render, scheduler
from brief.store import Store
from tests.helpers import art, cfg
from tests.test_llm import Fake

TZ = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 11, 22, 7, 0, tzinfo=TZ)
ARTICLES = [art(1, "Talks stall", 18), art(2, "Oil falls", 8), art(3, "Old news", 1, day=19)]
ANSWER = {
    "stories": [
        {"id": ARTICLES[0].id, "source": "FT", "also": [], "headline": "Talks <b>stall</b>", "summary": "The talks stalled.", "weight": 5,
         "topics": ["Energy"], "place": "Antalya"},
        {"id": ARTICLES[1].id, "source": "FT", "also": [], "headline": "Oil falls", "summary": "Oil fell.", "weight": 4,
         "topics": ["Energy", "Oil"], "place": ""},
    ],
    "lines": [], "reads": [],
}


class JobTest(unittest.TestCase):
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

    def run_job(self, chain, articles=ARTICLES, errors=()):
        return job.run(self.cfg, self.store, now=NOW, fetch=lambda _: (list(articles), list(errors)), chain=chain, send=self.send)

    def test_writes_saves_and_pushes(self):
        b = self.run_job([Fake("Claude", error=RuntimeError("down")), Fake("Gemini", ANSWER)])
        self.assertEqual(b.writer, "fake-1 (Gemini)")
        self.assertEqual(b.candidates, 2)  # the one from the 19th is outside the first 24 hours
        self.assertEqual(self.store.load("2026-11-22"), b)
        title, message, kw = self.pushes[0]
        self.assertIn("Sun 22 Nov", title)
        self.assertIn("• Talks <b>stall</b>", message)
        self.assertEqual(kw["click"], "https://brief.example/2026-11-22")
        self.assertEqual(self.store.state()["last_writer"], "fake-1 (Gemini)")

    def test_no_model_still_gives_a_brief_of_headlines(self):
        b = self.run_job([Fake("Claude", error=RuntimeError("down"))])
        self.assertEqual(b.writer, "")
        self.assertEqual([s.headline for s in b.stories], ["Talks stall", "Oil falls"])
        self.assertIn("No model could write it", self.pushes[0][1])
        self.assertEqual(self.pushes[0][2]["priority"], 4)

    def test_new_ft_edit_picks_join_the_brief_once_even_when_published_before_the_window(self):
        pick = art(4, "An FT Edit pick", 5, day=20, access="unlocked", via="FT Edit")  # two days old
        articles = [*ARTICLES, pick]
        b = self.run_job([Fake("Claude", ANSWER)], articles=articles)
        self.assertEqual(b.candidates, 3)  # the two in the window, and the pick
        self.assertEqual(self.store.state()["unlocked_seen"], [pick.id])
        later = job.run(self.cfg, self.store, now=NOW + timedelta(days=1), fetch=lambda _: (list(articles), []),
                        chain=[Fake("Claude", error=RuntimeError("down"))], send=self.send)
        self.assertEqual(later.candidates, 0)  # nothing new in the window, and the pick was already offered

    def test_every_feed_failing_raises_and_says_so(self):
        with self.assertRaises(job.NoFeeds):
            self.run_job([Fake("Claude", ANSWER)], articles=[], errors=["world: timed out"])
        self.assertEqual(self.pushes[0][0], "Morning brief failed")

    def test_next_window_starts_where_the_last_one_ended(self):
        self.run_job([Fake("Claude", ANSWER)])
        start, end = job.window(self.store, self.cfg, NOW + timedelta(days=1))
        self.assertEqual(start, NOW)

    def test_page_escapes_model_text_and_links_related_stories(self):
        b = self.run_job([Fake("Claude", ANSWER)])
        page = render.brief_page(b, TZ)
        self.assertIn("Talks &lt;b&gt;stall&lt;/b&gt;", page)
        self.assertNotIn("<b>stall", page)
        self.assertIn('href="#s2"', page)  # both are about Energy
        self.assertIn('aria-label="Weight 5 of 5"', page)
        self.assertNotIn('class="tw"', page)
        self.assertIn('class="tw"', render.brief_page(b, TZ, tweaks=True))

    def test_every_page_has_the_theme_switch_and_applies_a_choice_before_paint(self):
        b = self.run_job([Fake("Claude", ANSWER)])
        for page in (render.brief_page(b, TZ), render.archive_page([])):
            head, body = page.split("<body>")
            self.assertIn('localStorage.getItem("brief-theme")', head)  # before the stylesheet's first paint matters
            self.assertIn('<div class="theme" role="group" aria-label="Colour theme" hidden>', body)  # shown by its script
            for choice in ("auto", "light", "dark"):
                self.assertIn(f'data-theme-choice="{choice}"', body)
        self.assertIn(':root[data-theme="dark"]', render.CSS)
        self.assertIn(':root:not([data-theme="light"])', render.CSS)

    def test_collect_wires_feed_cache_when_using_real_feeds_fetch(self):
        seen_kwargs = {}

        def spy_fetch(sources, *, cache_path=None):
            seen_kwargs["cache_path"] = cache_path
            return list(ARTICLES), []

        with mock.patch("brief.feeds.fetch", spy_fetch):
            job.collect(self.cfg, self.store, NOW, push=False, fetch=feeds.fetch, send=self.send)
        self.assertEqual(seen_kwargs.get("cache_path"), self.store.root / "feed-cache.json")

    def test_all_paywalled_candidates_skip_llm_and_publish_empty_brief(self):
        shut = [art(1, "Paywalled 1", 18, access="paywalled"), art(2, "Paywalled 2", 8, access="paywalled")]
        provider = Fake("Claude", ANSWER)
        b = self.run_job([provider], articles=shut)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(b.stories, [])
        self.assertEqual(b.writer, "")
        self.assertEqual(b.candidates, 2)
        self.assertIn("Nothing new", self.pushes[0][1])

    def test_secrets_are_scrubbed_from_brief_failures(self):
        secret_cfg = cfg(
            self.tmp.name,
            ANTHROPIC_API_KEY="sk-ant-topsecret",
            GEMINI_API_KEY="AIzaTopSecret",
            OPENAI_API_KEY="sk-oa-topsecret",
            NTFY_URL="https://ntfy.example/super-secret-topic",
            NTFY_TOKEN="tk-ntfy-secret",
            TTS_API_KEY="sk-tts-secret",
        )
        chain = [
            Fake("Claude", error=RuntimeError("bad key sk-ant-topsecret and sk-tts-secret")),
            Fake("Gemini", error=RuntimeError("url https://ntfy.example/super-secret-topic?key=AIzaTopSecret")),
        ]
        b = job.run(
            secret_cfg, self.store, now=NOW,
            fetch=lambda _: (list(ARTICLES), ["world: leaked tk-ntfy-secret and sk-oa-topsecret"]),
            chain=chain, send=self.send,
        )
        joined = "\n".join(b.failures)
        for secret in ("sk-ant-topsecret", "AIzaTopSecret", "sk-oa-topsecret", "super-secret-topic", "tk-ntfy-secret", "sk-tts-secret"):
            self.assertNotIn(secret, joined)

    def test_publish_preserves_unlocked_seen_on_unlocked_feed_error_and_backfill(self):
        self.store.set_state(last_success="2026-11-21T07:00:00+01:00", unlocked_seen=["prev-pick"])
        # Transient FT Edit error with empty unlocked list must retain existing unlocked_seen.
        b = self.run_job([Fake("Claude", ANSWER)], errors=["FT FT Edit: timed out"])
        self.assertEqual(self.store.state()["unlocked_seen"], ["prev-pick"])
        self.assertEqual(self.store.state()["last_success"], b.issued)

        # Backfilling a past date must not overwrite last_success or unlocked_seen.
        past = job.Brief(
            date="2026-11-18",
            issued=b.issued,
            window_start=b.window_start,
            window_end=b.window_end,
            candidates=1,
            stories=b.stories,
            lines=[],
            reads=[],
            writer="backfill",
        )
        job.publish(self.cfg, self.store, past, push=False, unlocked=["old-pick"], now=NOW)
        self.assertEqual(self.store.load("2026-11-18"), past)
        self.assertEqual(self.store.state()["last_success"], b.issued)
        self.assertEqual(self.store.state()["unlocked_seen"], ["prev-pick"])

    def test_window_clamps_future_previous_window_end_to_now(self):
        future = job.Brief(
            date="2026-11-21",
            issued="2026-11-21T07:00:00+01:00",
            window_start="2026-11-20T07:00:00+01:00",
            window_end="2026-11-25T07:00:00+01:00",
            candidates=0,
            stories=[],
            lines=[],
            reads=[],
            writer="",
        )
        self.store.save(future)
        start, end = job.window(self.store, self.cfg, NOW)
        self.assertLessEqual(start, end)
        self.assertEqual((start, end), (NOW, NOW))

    def test_publish_calls_on_published_hook_best_effort(self):
        seen = []
        b = self.run_job([Fake("Claude", ANSWER)])
        pushed = job.publish(self.cfg, self.store, b, push=True, send=self.send, on_published=seen.append)
        self.assertTrue(pushed)
        self.assertEqual(seen, [b])

        def broken(_brief):
            raise RuntimeError("tts boom")

        with self.assertLogs("brief.job", level="ERROR"):
            pushed2 = job.publish(self.cfg, self.store, b, push=True, send=self.send, on_published=broken)
        self.assertTrue(pushed2)

    def test_collect_scrubs_secrets_before_truncating_feed_errors(self):
        secret = "sk-straddle-secret-999999999"
        secret_cfg = cfg(
            self.tmp.name,
            ANTHROPIC_API_KEY=secret,
            NTFY_URL="https://ntfy.example/my-hidden-topic/",
        )
        # Put secret right across index 500 so truncating before scrubbing would leak "sk-st".
        padded_error = ("a" * 495) + secret + " and /my-hidden-topic"
        with self.assertRaises(job.NoFeeds) as ctx:
            job.collect(secret_cfg, self.store, NOW, push=False, fetch=lambda _: ([], [padded_error]), send=self.send)
        self.assertNotIn("sk-st", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn("my-hidden-topic", self.store.state().get("last_error", ""))

    def test_cfg_secrets_scrubs_bare_ntfy_topic_and_unlocked_error_requires_prefix(self):
        secret_cfg = cfg(self.tmp.name, NTFY_URL="https://ntfy.example/sub/secret-topic-42/")
        b = job.run(
            secret_cfg, self.store, now=NOW,
            fetch=lambda _: (list(ARTICLES), ["world: mentioned secret-topic-42 and /secret-topic-42"]),
            chain=[Fake("Claude", ANSWER)], send=self.send,
        )
        joined = "\n".join(b.failures)
        self.assertNotIn("secret-topic-42", joined)

        # An unrelated feed error mentioning "FT Edit" in its message must NOT look like an unlocked feed error.
        self.store.set_state(unlocked_seen=["old-pick"])
        self.run_job([Fake("Claude", ANSWER)], errors=["BBC world: mentions FT Edit in error"])
        self.assertEqual(self.store.state()["unlocked_seen"], [])


class SchedulerTest(unittest.TestCase):
    def test_next_run_is_today_before_the_time_and_tomorrow_after(self):
        at = cfg().run_at
        self.assertEqual(scheduler.next_run(datetime(2026, 11, 22, 6, 59, tzinfo=TZ), at, TZ), datetime(2026, 11, 22, 7, 0, tzinfo=TZ))
        self.assertEqual(scheduler.next_run(datetime(2026, 11, 22, 7, 0, tzinfo=TZ), at, TZ), datetime(2026, 11, 23, 7, 0, tzinfo=TZ))

    def test_next_run_keeps_local_time_across_the_clock_change(self):
        at = cfg().run_at
        nxt = scheduler.next_run(datetime(2026, 3, 28, 8, 0, tzinfo=TZ), at, TZ)  # summer time starts on the 29th
        self.assertEqual((nxt.hour, nxt.utcoffset()), (7, timedelta(hours=2)))

    def test_catches_up_only_soon_after_and_only_once(self):
        at = cfg().run_at
        self.assertTrue(scheduler.due_now(datetime(2026, 11, 22, 9, 0, tzinfo=TZ), at, TZ, has_today=False))
        self.assertFalse(scheduler.due_now(datetime(2026, 11, 22, 9, 0, tzinfo=TZ), at, TZ, has_today=True))
        self.assertFalse(scheduler.due_now(datetime(2026, 11, 22, 12, 0, tzinfo=TZ), at, TZ, has_today=False))
        self.assertFalse(scheduler.due_now(datetime(2026, 11, 22, 6, 0, tzinfo=TZ), at, TZ, has_today=False))


class SampleTest(unittest.TestCase):
    def test_sample_brief_renders(self):
        from pathlib import Path

        from brief.model import Brief

        data = json.loads((Path(__file__).resolve().parent.parent / "samples" / "sample-brief.json").read_text(encoding="utf-8"))
        page = render.brief_page(Brief.from_dict(data), TZ)
        self.assertIn("For the weekend", page)  # 22 Nov 2026 is a Sunday
        self.assertIn("Sat 19:07", page)  # 18:07 GMT, shown in Amsterdam time


if __name__ == "__main__":
    unittest.main()
