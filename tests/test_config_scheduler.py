import tempfile
import threading
import unittest
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from brief import config, scheduler

TZ = ZoneInfo("Europe/Amsterdam")


class ConfigHardeningTest(unittest.TestCase):
    def _load(self, **env: str) -> config.Config:
        return config.load({"DATA_DIR": "/tmp", **env})

    def test_tts_fields_defaults_and_parsing(self):
        c = self._load()
        self.assertEqual(c.tts_api_key, "")
        self.assertEqual(c.tts_model, "tts-1")
        self.assertFalse(c.tts_auto)

        c2 = self._load(TTS_API_KEY="sk-tts-123", TTS_MODEL="tts-1-hd", TTS_AUTO="YES")
        self.assertEqual(c2.tts_api_key, "sk-tts-123")
        self.assertEqual(c2.tts_model, "tts-1-hd")
        self.assertTrue(c2.tts_auto)

        for truthy in ("1", "true", "True", "TRUE", "yes", "Yes"):
            self.assertTrue(self._load(TTS_AUTO=truthy).tts_auto, truthy)
        for falsy in ("", "0", "false", "no", "maybe"):
            self.assertFalse(self._load(TTS_AUTO=falsy).tts_auto, falsy)

    def test_max_window_hours_default_bounds_and_errors(self):
        self.assertEqual(self._load().max_window_hours, 72)
        self.assertEqual(self._load(MAX_WINDOW_HOURS="1").max_window_hours, 1)
        self.assertEqual(self._load(MAX_WINDOW_HOURS="336").max_window_hours, 336)
        for bad in ("0", "-1", "337", "abc", "12.5"):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(MAX_WINDOW_HOURS=bad)
                self.assertIn("MAX_WINDOW_HOURS", str(ctx.exception))

    def test_brief_url_validation_and_trailing_slash_stripping(self):
        self.assertEqual(self._load(BRIEF_URL="https://brief.example/").brief_url, "https://brief.example")
        self.assertEqual(self._load(BRIEF_URL="http://brief.internal:4960/sub/").brief_url, "http://brief.internal:4960/sub")
        for bad in (
            "ftp://brief.example",
            "javascript:alert(1)",
            "https:///path-only",
            "https://brief.example/with space",
            "https://brief.example/\nheader",
            "https://brief.example/\x7fdel",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(BRIEF_URL=bad)
                self.assertIn("BRIEF_URL", str(ctx.exception))

    def test_tts_url_rejects_whitespace_and_control_chars(self):
        self.assertEqual(self._load(TTS_URL="https://tts.example/v1/audio/speech").tts_url, "https://tts.example/v1/audio/speech")
        for bad in (
            "https://tts.example/audio speech",
            "https://tts.example/v1\r\nX-Inject: 1",
            "https://tts.example/v1\x00",
            "https://tts.example/v1\x7f",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(TTS_URL=bad)
                self.assertIn("TTS_URL", str(ctx.exception))

    def test_tts_voice_and_host_validation(self):
        self.assertEqual(self._load(TTS_VOICE="nova", HOST="127.0.0.1").tts_voice, "nova")
        for bad_voice in ("   ", "alloy\n", "alloy\x00", "alloy\x7f"):
            with self.subTest(voice=bad_voice):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(TTS_VOICE=bad_voice)
                self.assertIn("TTS_VOICE", str(ctx.exception))
        for bad_host in ("   ", "127.0.0.1 extra", "0.0.0.0\r\n", "0.0.0.0\x7f"):
            with self.subTest(host=bad_host):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(HOST=bad_host)
                self.assertIn("HOST", str(ctx.exception))

    def test_ntfy_token_validation_and_no_secret_echo(self):
        self.assertEqual(self._load(NTFY_TOKEN="tk_valid_123").ntfy_token, "tk_valid_123")
        for bad in ("secret\r\nInjected: 1", "secret\n", "secret\x00", "secret\x7f", "secret-café", "secret with space"):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(NTFY_TOKEN=bad)
                msg = str(ctx.exception)
                self.assertIn("NTFY_TOKEN", msg)
                self.assertNotIn("secret", msg)

    def test_ntfy_url_error_redacts_secret_topic_path(self):
        secret_topic = "my-ultra-secret-topic-999"
        for bad in (
            f"ftp://ntfy.example/{secret_topic}",
            f"https:///{secret_topic}",
            f"https://ntfy.example/{secret_topic}\n",
            f"https://ntfy.example/{secret_topic} extra",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError) as ctx:
                    self._load(NTFY_URL=bad)
                self.assertNotIn(secret_topic, str(ctx.exception))

    def test_case_insensitive_normalization_for_effort_and_tweaks(self):
        c = self._load(ANTHROPIC_EFFORT="HIGH", BRIEF_TWEAKS="TRUE")
        self.assertEqual(c.anthropic_effort, "high")
        self.assertTrue(c.tweaks)
        self.assertTrue(self._load(BRIEF_TWEAKS="Yes").tweaks)
        self.assertFalse(self._load(BRIEF_TWEAKS="False").tweaks)

    def test_load_sources_rejects_malformed_source_types_and_blank_section_names(self):
        cases = [
            ('source = "not-a-list"\n', "source"),
            ('source = ["not-a-table"]\n', "source"),
            ('[source]\nname = "SingleTable"\n[source.feeds]\na = "https://x.example/rss"\n', "source"),
            ('[[source]]\nname = "X"\n[source.feeds]\n"" = "https://x.example/rss"\n', "section"),
            ('[[source]]\nname = "X"\n[source.feeds]\n"   " = "https://x.example/rss"\n', "section"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.toml"
            for text, expect in cases:
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaises(config.ConfigError) as ctx:
                        config.load_sources(path)
                    self.assertIn(expect, str(ctx.exception).lower())


class _UTCClock:
    """Deterministic UTC clock for testing DST transitions without wall-clock drift."""

    def __init__(self, start_utc: datetime):
        self.utc = start_utc.astimezone(timezone.utc)
        self.waits: list[float] = []

    def now(self, tz: ZoneInfo) -> datetime:
        return self.utc.astimezone(tz)


class _ClockEvent(threading.Event):
    def __init__(self, clock: _UTCClock, on_wait=None):
        super().__init__()
        self._clock = clock
        self._on_wait = on_wait

    def wait(self, timeout=None):
        if self.is_set():
            return True
        if timeout is not None:
            self._clock.waits.append(timeout)
            self._clock.utc += timedelta(seconds=timeout)
        if self._on_wait is not None:
            self._on_wait()
        return self.is_set()


class SchedulerDSTAndResilienceTest(unittest.TestCase):
    def test_next_run_does_not_double_run_during_dst_fall_back_fold(self):
        # Europe/Amsterdam falls back on 2026-10-25 from 03:00+02:00 to 02:00+01:00.
        # At 01:05 UTC (02:05+01:00, fold=1), the 02:30+02:00 (00:30 UTC) run has ALREADY passed.
        now_in_fold = datetime(2026, 10, 25, 1, 5, tzinfo=timezone.utc).astimezone(TZ)
        nxt = scheduler.next_run(now_in_fold, dtime(2, 30), TZ)
        self.assertGreater(nxt.astimezone(timezone.utc), now_in_fold.astimezone(timezone.utc))
        self.assertEqual(nxt.date().isoformat(), "2026-10-26")

    def test_next_run_and_due_now_resolve_non_existent_spring_forward_time(self):
        # Europe/Amsterdam springs forward on 2026-03-29: 02:00 -> 03:00 (02:30 does not exist).
        before_gap = datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc).astimezone(TZ)  # 01:30+01:00
        nxt = scheduler.next_run(before_gap, dtime(2, 30), TZ)
        # Resolved instant must round-trip cleanly in TZ (i.e. a real wall time, 03:30+02:00 = 01:30 UTC).
        self.assertEqual(nxt.astimezone(timezone.utc).astimezone(TZ), nxt)
        self.assertEqual(nxt.astimezone(timezone.utc), datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc))

        # Wait across the spring-forward gap takes 60 real minutes, not 120.
        clock = _UTCClock(before_gap)
        stop = _ClockEvent(clock)
        scheduler._wait_until(nxt, TZ, stop, clock.now)
        self.assertEqual(sum(clock.waits), 3600.0)

        # due_now works in UTC across the spring-forward transition.
        after_gap = datetime(2026, 3, 29, 2, 0, tzinfo=timezone.utc).astimezone(TZ)  # 04:00+02:00
        self.assertTrue(scheduler.due_now(after_gap, dtime(2, 30), TZ, has_today=False))

    def test_retries_do_not_drift_across_dst_fall_back_or_spring_forward(self):
        # 2026-10-25 00:50 UTC is 02:50+02:00; +15 min in real time is 01:05 UTC (02:05+01:00 fold=1).
        for start_utc in (
            datetime(2026, 10, 25, 0, 50, tzinfo=timezone.utc),  # fall-back
            datetime(2026, 3, 29, 0, 50, tzinfo=timezone.utc),   # spring-forward
        ):
            with self.subTest(start_utc=start_utc):
                clock = _UTCClock(start_utc)
                stop = _ClockEvent(clock)
                attempts_utc: list[datetime] = []
                done = False

                def flaky():
                    nonlocal done
                    attempts_utc.append(clock.utc)
                    if len(attempts_utc) < 2:
                        raise RuntimeError("transient")
                    done = True

                ok = scheduler._run_with_retries(
                    dtime(7, 0), TZ, flaky, lambda: done, stop,
                    retry_delay=timedelta(minutes=15), max_retries=2, now_fn=clock.now,
                )
                self.assertTrue(ok)
                self.assertEqual(len(attempts_utc), 2)
                self.assertEqual(attempts_utc[1] - attempts_utc[0], timedelta(minutes=15))

    def test_loop_skips_run_when_has_today_is_true_after_wait(self):
        clock = _UTCClock(datetime(2026, 11, 22, 5, 59, tzinfo=timezone.utc))  # 06:59+01:00
        calls = 0

        def job_fn():
            nonlocal calls
            calls += 1
            stop.set()

        # Stop after the first wait reaches 07:00+01:00 (2nd wait call enters the next day).
        def on_wait():
            if len(clock.waits) >= 2:
                stop.set()

        stop = _ClockEvent(clock, on_wait=on_wait)
        scheduler.loop(dtime(7, 0), TZ, job_fn, lambda: True, stop, now_fn=clock.now)
        self.assertEqual(calls, 0)

    def test_loop_survives_unexpected_error_and_recovers_after_backoff(self):
        clock = _UTCClock(datetime(2026, 11, 22, 5, 59, tzinfo=timezone.utc))  # 06:59+01:00
        has_today_calls = 0
        ran = []

        def on_wait():
            if len(clock.waits) > 2000:
                stop.set()

        stop = _ClockEvent(clock, on_wait=on_wait)

        def flaky_has_today():
            nonlocal has_today_calls
            has_today_calls += 1
            if has_today_calls == 1:
                raise OSError("transient disk error")
            return bool(ran)

        def job_fn():
            ran.append(clock.utc)
            stop.set()

        with self.assertLogs("brief.scheduler", level="ERROR"):
            scheduler.loop(dtime(7, 0), TZ, job_fn, flaky_has_today, stop, now_fn=clock.now)
        self.assertEqual(len(ran), 1)

    def test_loop_retries_catch_up_after_transient_error_instead_of_skipping_today(self):
        # Start at 08:00+01:00 (07:00 UTC) — after BRIEF_TIME (07:00), within 4h CATCH_UP.
        start_utc = datetime(2026, 11, 22, 7, 0, tzinfo=timezone.utc)
        clock = _UTCClock(start_utc)
        has_today_calls = 0
        ran = []

        def on_wait():
            if len(clock.waits) > 50:
                stop.set()

        stop = _ClockEvent(clock, on_wait=on_wait)

        def flaky_has_today():
            nonlocal has_today_calls
            has_today_calls += 1
            if has_today_calls == 1:
                raise OSError("transient disk error")
            return bool(ran)

        def job_fn():
            ran.append(clock.utc)
            stop.set()

        with self.assertLogs("brief.scheduler", level="ERROR"):
            scheduler.loop(dtime(7, 0), TZ, job_fn, flaky_has_today, stop, now_fn=clock.now)
        self.assertEqual(len(ran), 1)
        # Must run today's catch-up right after LOOP_ERROR_BACKOFF (08:01+01:00), NOT tomorrow!
        self.assertEqual(ran[0], start_utc + timedelta(seconds=scheduler.LOOP_ERROR_BACKOFF))


if __name__ == "__main__":
    unittest.main()
