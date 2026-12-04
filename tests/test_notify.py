import http.client
import json
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, time as dtime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from brief import config, job, notify, scheduler

TZ = ZoneInfo("Europe/Amsterdam")


def _serve(handler_cls):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class NotifyTest(unittest.TestCase):
    def test_empty_or_invalid_url_returns_false_without_network(self):
        with mock.patch("brief.notify.urllib.request.build_opener") as m_opener:
            for bad in ("", "ftp://ntfy.example/topic", "javascript:alert(1)/topic", "https:///topic", "https://ntfy.example/"):
                self.assertFalse(notify.send(bad, "tok", "Title", "Body"), bad)
            m_opener.assert_not_called()

    def test_send_posts_json_payload_and_bearer_token(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, dict(self.headers), body))
                self.send_response(200)
                self.end_headers()

        httpd, base = _serve(Handler)
        try:
            ok = notify.send(f"{base}/brief-topic", "secret-token", "Morning brief", "Line 1",
                             click="https://brief.example/2026-11-22", priority=4, tags=["newspaper"])
            self.assertTrue(ok)
            self.assertEqual(len(received), 1)
            path, headers, payload = received[0]
            self.assertEqual(path, "/")
            self.assertEqual(headers.get("Authorization"), "Bearer secret-token")
            self.assertEqual(headers.get("Content-Type"), "application/json")
            self.assertEqual(payload, {
                "topic": "brief-topic",
                "title": "Morning brief",
                "message": "Line 1",
                "click": "https://brief.example/2026-11-22",
                "priority": 4,
                "tags": ["newspaper"],
            })
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_send_retries_transient_5xx_with_jitter_and_recovers(self):
        statuses = [503, 502, 200]
        calls = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                code = statuses[min(calls, len(statuses) - 1)]
                calls += 1
                self.send_response(code)
                self.end_headers()

        httpd, base = _serve(Handler)
        try:
            with (
                mock.patch("brief.notify.random.uniform", side_effect=[0.1, 0.2]),
                mock.patch("brief.notify.time.sleep") as m_sleep,
            ):
                ok = notify.send(f"{base}/alerts", "", "Brief", "Ready", retries=3, backoff=0.5)
            self.assertTrue(ok)
            self.assertEqual(calls, 3)
            self.assertEqual([round(c.args[0], 3) for c in m_sleep.call_args_list], [0.6, 1.2])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_send_retries_network_error_until_exhausted_then_returns_false(self):
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = urllib.error.URLError("connection reset")
        with (
            mock.patch("brief.notify.urllib.request.build_opener", return_value=fake_opener),
            mock.patch("brief.notify.random.uniform", side_effect=[0.05, 0.1]),
            mock.patch("brief.notify.time.sleep") as m_sleep,
        ):
            ok = notify.send("https://ntfy.example/alerts", "", "Brief", "Ready", retries=2, backoff=0.25)
        self.assertFalse(ok)
        self.assertEqual(fake_opener.open.call_count, 3)
        self.assertEqual([round(c.args[0], 3) for c in m_sleep.call_args_list], [0.3, 0.6])

    def test_send_does_not_retry_permanent_4xx(self):
        calls = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                calls += 1
                self.send_response(403)
                self.end_headers()

        httpd, base = _serve(Handler)
        try:
            with mock.patch("brief.notify.time.sleep") as m_sleep:
                ok = notify.send(f"{base}/alerts", "", "Brief", "Ready", retries=3, backoff=0.5)
            self.assertFalse(ok)
            self.assertEqual(calls, 1)
            m_sleep.assert_not_called()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_send_rejects_invalid_token_upfront_and_scrubs_logs(self):
        with (
            mock.patch("brief.notify.urllib.request.build_opener") as m_opener,
            self.assertLogs("brief.notify", level="WARNING") as cm,
        ):
            for bad_tok in ("tok\r\nX-Evil: 1", "tok\n", "tok\x00", "tok-café", "tok with space"):
                self.assertFalse(notify.send("https://ntfy.example/secret-topic", bad_tok, "Brief", "Body"))
        m_opener.assert_not_called()
        for line in cm.output:
            self.assertNotIn("tok", line)
            self.assertNotIn("secret-topic", line)

        # Query params and URL-encoded tokens are also scrubbed via shared llm.scrub_secrets.
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = urllib.error.URLError("failed https://ntfy.example/ok?auth=secret99&token=tk%2B1")
        with (
            mock.patch("brief.notify.urllib.request.build_opener", return_value=fake_opener),
            self.assertLogs("brief.notify", level="WARNING") as cm_q,
        ):
            self.assertFalse(notify.send("https://ntfy.example/ok", "tk+1", "Brief", "Body", retries=0))
        for line in cm_q.output:
            self.assertNotIn("secret99", line)
            self.assertNotIn("tk%2B1", line)
            self.assertNotIn("/ok", line)

        # Non-retryable invalid header/URL errors are not retried and secrets are scrubbed from warnings.
        for exc in (
            ValueError("Invalid header value b'Bearer tk-secret-99' for https://ntfy.example/hidden-topic"),
            http.client.InvalidURL("URL https://ntfy.example/hidden-topic has invalid control chars tk-secret-99"),
        ):
            fake_opener = mock.Mock()
            fake_opener.open.side_effect = exc
            with (
                mock.patch("brief.notify.urllib.request.build_opener", return_value=fake_opener),
                mock.patch("brief.notify.time.sleep") as m_sleep,
                self.assertLogs("brief.notify", level="WARNING") as cm2,
            ):
                self.assertFalse(notify.send("https://ntfy.example/hidden-topic", "tk-secret-99", "Brief", "Body", retries=3))
            self.assertEqual(fake_opener.open.call_count, 1)
            m_sleep.assert_not_called()
            for line in cm2.output:
                self.assertNotIn("tk-secret-99", line)
                self.assertNotIn("hidden-topic", line)

    def test_send_blocks_redirects_without_leaking_auth(self):
        redirected_hits = []

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                redirected_hits.append(("GET", dict(self.headers)))
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                redirected_hits.append(("POST", dict(self.headers)))
                self.send_response(200)
                self.end_headers()

        target_httpd, target_base = _serve(TargetHandler)

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", f"{target_base}/leak")
                self.end_headers()

        redir_httpd, redir_base = _serve(RedirectHandler)
        try:
            ok = notify.send(f"{redir_base}/topic", "secret-bearer", "Title", "Body", retries=1)
            self.assertFalse(ok)
            self.assertEqual(redirected_hits, [])
        finally:
            redir_httpd.shutdown()
            redir_httpd.server_close()
            target_httpd.shutdown()
            target_httpd.server_close()

    def test_send_supports_reverse_proxied_subpath_urls(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                self.send_response(200)
                self.end_headers()

        httpd, base = _serve(Handler)
        try:
            ok = notify.send(f"{base}/ntfy/my-topic", "", "Title", "Body")
            self.assertTrue(ok)
            self.assertEqual(received, [("/ntfy/", {"topic": "my-topic", "title": "Title", "message": "Body", "priority": 3, "tags": []})])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_send_honors_retry_after_on_429(self):
        calls = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                calls += 1
                if calls == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "7")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()

        httpd, base = _serve(Handler)
        try:
            with mock.patch("brief.notify.time.sleep") as m_sleep:
                ok = notify.send(f"{base}/alerts", "", "Brief", "Ready", retries=2, backoff=0.5)
            self.assertTrue(ok)
            self.assertEqual(calls, 2)
            self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [7.0])
        finally:
            httpd.shutdown()
            httpd.server_close()


class ConfigLoadErrorTest(unittest.TestCase):
    def test_ntfy_url_rejects_bad_scheme_missing_netloc_or_missing_topic(self):
        bad_urls = {
            "ftp://ntfy.example/topic": "http(s) URL",
            "javascript:alert(1)/topic": "http(s) URL",
            "file:///tmp/topic": "http(s) URL",
            "/just-a-path": "http(s) URL",
            "https:///topic": "http(s) URL",
            "https://ntfy.example": "must name a topic",
            "https://ntfy.example/": "must name a topic",
        }
        for url, expect in bad_urls.items():
            with self.subTest(url=url):
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load({"DATA_DIR": "/tmp", "NTFY_URL": url})
                self.assertIn(expect, str(ctx.exception))

    def test_ntfy_url_accepts_valid_http_https_and_empty(self):
        for url in ("", "https://ntfy.example/my-topic", "http://ntfy.internal:8080/alerts"):
            c = config.load({"DATA_DIR": "/tmp", "NTFY_URL": url})
            self.assertEqual(c.ntfy_url, url)

    def test_config_load_rejects_invalid_env_settings(self):
        cases = [
            ({"BRIEF_TIME": "25:00"}, "BRIEF_TIME"),
            ({"BRIEF_TIME": "7am"}, "BRIEF_TIME"),
            ({"ANTHROPIC_EFFORT": "ultra"}, "ANTHROPIC_EFFORT"),
            ({"BRIEF_MODE": "hybrid"}, "BRIEF_MODE"),
            ({"PORT": "not-a-port"}, "PORT"),
            ({"PORT": "70000"}, "PORT"),
            ({"PORT": "-1"}, "PORT"),
            ({"TZ": "Mars/Olympus_Mons"}, "TZ"),
        ]
        for env, expect in cases:
            with self.subTest(env=env):
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load({"DATA_DIR": "/tmp", **env})
                self.assertIn(expect, str(ctx.exception))

    def test_sources_rejects_url_without_netloc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.toml"
            path.write_text('[[source]]\nname = "X"\n[source.feeds]\na = "https:///missing-host"\n', encoding="utf-8")
            with self.assertRaises(config.ConfigError) as ctx:
                config.load({"DATA_DIR": tmp, "SOURCES_FILE": str(path)})
            self.assertIn("must be a feed URL", str(ctx.exception))


class FakeClock:
    """Deterministic clock paired with a stop event that advances time whenever scheduler waits."""

    def __init__(self, start: datetime):
        self.current = start
        self.waits: list[float] = []

    def now(self, tz: ZoneInfo) -> datetime:
        return self.current.astimezone(tz)


class ClockEvent(threading.Event):
    def __init__(self, clock: FakeClock, on_wait=None):
        super().__init__()
        self._clock = clock
        self._on_wait = on_wait

    def wait(self, timeout=None):
        if self.is_set():
            return True
        if timeout is not None:
            self._clock.waits.append(timeout)
            self._clock.current += timedelta(seconds=timeout)
        if self._on_wait is not None:
            self._on_wait()
        return self.is_set()


class SchedulerRetryTest(unittest.TestCase):
    def test_retries_and_recovers_after_transient_no_feeds_outage(self):
        clock = FakeClock(datetime(2026, 11, 22, 7, 0, tzinfo=TZ))
        stop = ClockEvent(clock)
        done = False
        attempts: list[datetime] = []

        def flaky_job():
            nonlocal done
            attempts.append(clock.now(TZ))
            if len(attempts) < 3:
                raise job.NoFeeds("Every feed failed")
            done = True

        ok = scheduler._run_with_retries(
            dtime(7, 0), TZ, flaky_job, lambda: done, stop,
            retry_delay=timedelta(minutes=15), max_retries=3, now_fn=clock.now,
        )
        self.assertTrue(ok)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[1] - attempts[0], timedelta(minutes=15))
        self.assertEqual(attempts[2] - attempts[1], timedelta(minutes=15))

    def test_bounds_retries_and_gives_up_until_tomorrow(self):
        clock = FakeClock(datetime(2026, 11, 22, 7, 0, tzinfo=TZ))
        stop = ClockEvent(clock)
        attempts: list[datetime] = []

        def failing_job():
            attempts.append(clock.now(TZ))
            raise job.NoFeeds("Every feed failed")

        ok = scheduler._run_with_retries(
            dtime(7, 0), TZ, failing_job, lambda: False, stop,
            retry_delay=timedelta(minutes=15), max_retries=3, now_fn=clock.now,
        )
        self.assertFalse(ok)
        # 1 initial attempt + 3 bounded retries
        self.assertEqual(len(attempts), 4)
        self.assertEqual(attempts[-1] - attempts[0], timedelta(minutes=45))

    def test_skips_retries_when_todays_brief_already_exists(self):
        clock = FakeClock(datetime(2026, 11, 22, 7, 0, tzinfo=TZ))
        stop = ClockEvent(clock)
        calls = 0

        def failing_after_save():
            nonlocal calls
            calls += 1
            raise RuntimeError("post-save glitch")

        ok = scheduler._run_with_retries(
            dtime(7, 0), TZ, failing_after_save, lambda: True, stop,
            retry_delay=timedelta(minutes=15), max_retries=3, now_fn=clock.now,
        )
        self.assertTrue(ok)
        self.assertEqual(calls, 1)
        self.assertEqual(clock.waits, [])

    def test_stop_event_interrupts_pending_retry(self):
        clock = FakeClock(datetime(2026, 11, 22, 7, 0, tzinfo=TZ))
        stop = ClockEvent(clock)
        stop._on_wait = stop.set
        calls = 0

        def failing_job():
            nonlocal calls
            calls += 1
            raise job.NoFeeds("Every feed failed")

        ok = scheduler._run_with_retries(
            dtime(7, 0), TZ, failing_job, lambda: False, stop,
            retry_delay=timedelta(minutes=15), max_retries=3, now_fn=clock.now,
        )
        self.assertFalse(ok)
        self.assertEqual(calls, 1)

    def test_loop_retries_before_sleeping_to_next_day(self):
        clock = FakeClock(datetime(2026, 11, 22, 6, 59, tzinfo=TZ))
        stop = ClockEvent(clock)
        done = False
        attempts: list[datetime] = []

        def scheduled_job():
            nonlocal done
            attempts.append(clock.now(TZ))
            if len(attempts) == 1:
                raise job.NoFeeds("temporary outage")
            done = True
            stop.set()  # end the loop cleanly once today's brief succeeds

        scheduler.loop(
            dtime(7, 0), TZ, scheduled_job, lambda: done, stop,
            retry_delay=timedelta(minutes=15), max_retries=3, now_fn=clock.now,
        )
        self.assertEqual(attempts, [
            datetime(2026, 11, 22, 7, 0, tzinfo=TZ),
            datetime(2026, 11, 22, 7, 15, tzinfo=TZ),
        ])


if __name__ == "__main__":
    unittest.main()
