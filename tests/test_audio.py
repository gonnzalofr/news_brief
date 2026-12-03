from __future__ import annotations

import gzip
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import wave
from contextlib import redirect_stderr, redirect_stdout
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from brief import __main__ as cli
from brief import audio, config, render, server
from brief.model import Brief, Line, Read, Story
from brief.store import Store
from tests.helpers import cfg

TZ = ZoneInfo("Europe/Amsterdam")
SAMPLE_PATH = Path(__file__).resolve().parent.parent / "samples" / "sample-brief.json"
ITUNES_NS = {"itunes": audio.ITUNES_NS, "atom": audio.ATOM_NS}


def _sample_brief(day: str = "2026-11-22") -> Brief:
    data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    data["date"] = day
    data["issued"] = f"{day}T07:00:00+01:00"
    return Brief.from_dict(data)


def _mini_brief(day: str = "2026-11-21", *, stories: list[Story] | None = None, lines: list[Line] | None = None,
                reads: list[Read] | None = None, writer: str = "claude-opus-5-5 (Claude)") -> Brief:
    default_stories = [
        Story(
            id=f"s-{day}",
            url=f"https://news.example/{day}/lead",
            headline="Central bank cuts rates by 25bps",
            summary="Officials said inflation fell to 2.1% y-o-y after a $1.5bn liquidity plan.",
            weight=5,
            topics=["Economy"],
            place="London",
            published=f"{day}T05:30:00+00:00",
            also=[],
            source="FT",
            access="unlocked",
            via="FT Edit",
        )
    ]
    return Brief(
        date=day,
        issued=f"{day}T07:00:00+01:00",
        window_start=f"{day}T00:00:00+01:00",
        window_end=f"{day}T07:00:00+01:00",
        candidates=18,
        stories=default_stories if stories is None else stories,
        lines=[] if lines is None else lines,
        reads=[] if reads is None else reads,
        writer=writer,
        failures=[],
    )


def _make_wav_bytes(seconds: int = 3, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * (rate * seconds))
    return buf.getvalue()


class ScriptCompilerTest(unittest.TestCase):
    def test_sample_brief_compiles_to_natural_three_to_five_minute_british_script(self):
        script = audio.compile_script(_sample_brief("2026-11-22"))
        words = script.split()
        est_seconds = audio.estimate_duration_seconds(script)

        self.assertIn("Good morning. This is your Morning Brief for Sunday, 22 November.", script)
        self.assertIn("Our lead story this morning, from Antalya, reported by the Financial Times.", script)
        self.assertIn("In the Strait of Hormuz, the Guardian reports.", script)
        self.assertIn("Deutsche Welle", script)
        self.assertIn("8.5 per cent", script)
        self.assertIn("7.5 billion dollar deal", script)
        self.assertIn("7.25 billion dollar settlement", script)
        self.assertIn("620 billion euro boom", script)
        self.assertIn("Also today, in brief.", script)
        self.assertIn("And for the weekend", script)
        self.assertIn("That is your Morning Brief for Sunday, 22 November.", script)
        self.assertNotIn("http://", script)
        self.assertNotIn("https://", script)
        # Target 3-5 minute spoken briefing (~400-750 words at 150 wpm).
        self.assertGreaterEqual(len(words), 400)
        self.assertLessEqual(len(words), 760)
        self.assertGreaterEqual(est_seconds, 160)
        self.assertLessEqual(est_seconds, 320)

    def test_strips_urls_markdown_html_and_expands_abbreviations(self):
        dirty = _mini_brief(
            "2026-11-24",
            stories=[
                Story(
                    id="s-dirty",
                    url="https://news.example/story",
                    headline="U.S. & U.K. agree **R&D** pact worth $5bn — [read more](https://evil.example/a)",
                    summary=(
                        "See https://example.com/full and www.example.org/doc for <b>details</b>. "
                        "Spending rises 12.5% y-o-y vs. 25bps last yr, e.g. £2.4m in grants; "
                        'an aide said "wait."'
                    ),
                    weight=5,
                    topics=["Tech"],
                    place="London",
                    published="2026-11-24T05:00:00+00:00",
                    source="BBC",
                    access="free",
                )
            ],
        )
        script = audio.compile_script(dirty)
        self.assertNotIn("https://", script)
        self.assertNotIn("www.example.org", script)
        self.assertNotIn("**", script)
        self.assertNotIn("<b>", script)
        self.assertNotIn("](", script)
        self.assertNotIn('wait.".', script)
        self.assertIn("US and UK agree research and development pact worth 5 billion dollars", script)
        self.assertIn("12.5 per cent year on year versus 25 basis points last year, for example 2.4 million pounds in grants", script)
        self.assertIn("Tuesday, 24 November", script)

    def test_empty_and_fallback_briefs_compile_cleanly(self):
        empty = _mini_brief("2026-11-25", stories=[], lines=[], reads=[])
        empty_script = audio.compile_script(empty)
        self.assertIn("Wednesday, 25 November", empty_script)
        self.assertIn("nothing new", empty_script.lower())
        self.assertNotIn("Also today", empty_script)

        fallback = _mini_brief("2026-11-26", writer="")
        fallback.stories[0].weight = 0
        fb_script = audio.compile_script(fallback)
        self.assertIn("compiled directly from the outlets' headlines", fb_script)
        self.assertIn("25 basis points", fb_script)


class ConfigAndFilenameValidationTest(unittest.TestCase):
    def test_tts_config_defaults_and_validation(self):
        c = cfg()
        self.assertEqual((c.tts_url, c.tts_voice, c.tts_format), ("", "alloy", "mp3"))

        c2 = cfg(TTS_URL="http://127.0.0.1:8880/v1/audio/speech", TTS_VOICE="bm_george", TTS_FORMAT="WAV")
        self.assertEqual(c2.tts_url, "http://127.0.0.1:8880/v1/audio/speech")
        self.assertEqual(c2.tts_voice, "bm_george")
        self.assertEqual(c2.tts_format, "wav")

        for bad_url in ("file:///etc/passwd", "ftp://tts.local/v1", "not-a-url"):
            with self.assertRaises(config.ConfigError):
                cfg(TTS_URL=bad_url)
        with self.assertRaises(config.ConfigError):
            cfg(TTS_FORMAT="flac")

    def test_strict_audio_filename_and_range_parsing(self):
        self.assertEqual(audio.parse_audio_filename("2026-11-22.mp3"), ("2026-11-22", "mp3"))
        self.assertEqual(audio.parse_audio_filename("2026-11-22.wav"), ("2026-11-22", "wav"))
        self.assertEqual(audio.parse_audio_filename("2026-11-22.ogg"), ("2026-11-22", "ogg"))
        for bad in (
            "../2026-11-22.mp3",
            "2026-11-22.json",
            "2026-11-22.mp3\n",
            "2026-02-30.mp3",
            "2026-11-22.exe",
            "sub/2026-11-22.mp3",
            "not-a-date.mp3",
        ):
            self.assertIsNone(audio.parse_audio_filename(bad), bad)

        self.assertEqual(audio.parse_byte_range("bytes=0-15", 100), (0, 15))
        self.assertEqual(audio.parse_byte_range("bytes=0-500", 100), (0, 99))
        self.assertEqual(audio.parse_byte_range("bytes=80-", 100), (80, 99))
        self.assertEqual(audio.parse_byte_range("bytes=-10", 100), (90, 99))
        self.assertEqual(audio.parse_byte_range("bytes=-500", 100), (0, 99))
        self.assertEqual(audio.parse_byte_range("bytes=100-110", 100), "unsatisfiable")
        self.assertEqual(audio.parse_byte_range("bytes=20-10", 100), "unsatisfiable")
        self.assertEqual(audio.parse_byte_range("bytes=-0", 100), "unsatisfiable")
        self.assertIsNone(audio.parse_byte_range("items=0-5", 100))
        self.assertIsNone(audio.parse_byte_range("bytes=0-5, 10-15", 100))


class StubTtsAndCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.requests: list[dict] = []
        self.response_status = 200
        self.response_body = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"FAKE-MP3-AUDIO-DATA-" * 8)

        outer = self

        class TtsStub(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                outer.requests.append({
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "body": json.loads(raw.decode("utf-8")),
                })
                self.send_response(outer.response_status)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(outer.response_body)))
                self.end_headers()
                self.wfile.write(outer.response_body)

        self.tts_httpd = ThreadingHTTPServer(("127.0.0.1", 0), TtsStub)
        self.tts_port = self.tts_httpd.server_address[1]
        self.tts_thread = threading.Thread(target=self.tts_httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.tts_thread.start()
        self.tts_url = f"http://127.0.0.1:{self.tts_port}/v1/audio/speech"

        self.store = Store(Path(self.tmp.name))
        self.store.save(_mini_brief("2026-11-21"))
        self.store.save(_sample_brief("2026-11-22"))

    def tearDown(self):
        self.tts_httpd.shutdown()
        self.tts_httpd.server_close()
        self.tts_thread.join(timeout=5)
        self.tmp.cleanup()

    def run_cli(self, env_extra: dict[str, str], *argv: str):
        base_env = {
            "DATA_DIR": self.tmp.name,
            "TZ": "Europe/Amsterdam",
            "NTFY_URL": "",
            "BRIEF_URL": "https://brief.example",
            "TTS_URL": "",
            "TTS_VOICE": "",
            "TTS_FORMAT": "",
        }
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, base_env | env_extra), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_script_only_cli_prints_script_with_zero_network_calls(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call network")):
            code, out, err = self.run_cli({}, "audio", "--script-only")
        self.assertEqual(code, 0, err)
        self.assertIn("Sunday, 22 November", out)
        self.assertIn("Our lead story this morning", out)
        self.assertFalse((Path(self.tmp.name) / "audio").exists())

        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not call network")):
            code, out2, _ = self.run_cli({}, "audio", "2026-11-21", "--script-only")
        self.assertEqual(code, 0)
        self.assertIn("Saturday, 21 November", out2)
        self.assertIn("25 basis points", out2)

        # Missing date exits 1 clearly.
        code_miss, _, err_miss = self.run_cli({}, "audio", "2020-01-01", "--script-only")
        self.assertEqual(code_miss, 1)
        self.assertIn("No brief for 2020-01-01", err_miss)

    def test_stubbed_tts_synthesis_atomic_write_sidecar_skip_and_force(self):
        # Missing TTS_URL fails cleanly.
        code, _, err = self.run_cli({}, "audio", "2026-11-22")
        self.assertEqual(code, 1)
        self.assertIn("TTS_URL", err)

        env = {"TTS_URL": self.tts_url, "TTS_VOICE": "bm_george", "TTS_FORMAT": "mp3"}
        code, out, err = self.run_cli(env, "audio", "2026-11-22")
        self.assertEqual(code, 0, err)
        self.assertIn("2026-11-22: wrote", out)
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(req["path"], "/v1/audio/speech")
        self.assertEqual(req["body"]["voice"], "bm_george")
        self.assertEqual(req["body"]["response_format"], "mp3")
        self.assertIn("Sunday, 22 November", req["body"]["input"])

        audio_dir = Path(self.tmp.name) / "audio"
        mp3_path = audio_dir / "2026-11-22.mp3"
        meta_path = audio_dir / "2026-11-22.json"
        self.assertEqual(mp3_path.read_bytes(), self.response_body)
        # No stray temp files left from atomic write.
        self.assertEqual([p.name for p in audio_dir.iterdir() if p.name.startswith(".2026")], [])

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["bytes"], len(self.response_body))
        self.assertEqual(meta["voice"], "bm_george")
        self.assertGreater(meta["duration_seconds"], 120)
        self.assertTrue(meta["generated_at"])

        # Re-running without --force skips TTS call.
        code2, out2, _ = self.run_cli(env, "audio", "2026-11-22")
        self.assertEqual(code2, 0)
        self.assertIn("already exists", out2)
        self.assertEqual(len(self.requests), 1)

        # Re-running with --force and wav format replaces the mp3 and measures exact WAV duration.
        self.response_body = _make_wav_bytes(seconds=4)
        code3, out3, err3 = self.run_cli(env | {"TTS_FORMAT": "wav"}, "audio", "2026-11-22", "--force")
        self.assertEqual(code3, 0, err3)
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(mp3_path.exists())
        wav_path = audio_dir / "2026-11-22.wav"
        self.assertEqual(wav_path.read_bytes(), self.response_body)
        meta2 = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta2["duration_seconds"], 4)
        self.assertEqual(meta2["format"], "wav")

    def test_tts_http_error_leaves_no_partial_file(self):
        self.response_status = 502
        self.response_body = b"bad gateway"
        code, _, err = self.run_cli({"TTS_URL": self.tts_url}, "audio", "2026-11-21")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 502", err)
        self.assertFalse((Path(self.tmp.name) / "audio" / "2026-11-21.mp3").exists())


class AudioServerAndPodcastTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = cfg(
            self.tmp.name,
            HOST="127.0.0.1",
            PORT="0",
            BRIEF_MODE="external",
            BRIEF_URL="https://brief.example",
        )
        self.store = Store(self.cfg.data_dir)
        self.store.save(_mini_brief("2026-11-21"))
        self.store.save(_sample_brief("2026-11-22"))

        self.httpd = server.serve(self.cfg, self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, method: str, path: str, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def _write_episode(self, day: str, payload: bytes, ext: str = "mp3", duration: int = 204, voice: str = "bm_george"):
        adir = Path(self.tmp.name) / "audio"
        adir.mkdir(parents=True, exist_ok=True)
        (adir / f"{day}.{ext}").write_bytes(payload)
        (adir / f"{day}.json").write_text(
            json.dumps({
                "date": day,
                "format": ext,
                "filename": f"{day}.{ext}",
                "bytes": len(payload),
                "duration_seconds": duration,
                "generated_at": f"{day}T07:05:00+01:00",
                "voice": voice,
            }),
            encoding="utf-8",
        )

    def test_podcast_xml_empty_and_populated(self):
        # Empty podcast feed is still valid RSS 2.0 + iTunes XML.
        status, headers, body = self.request("GET", "/podcast.xml")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/rss+xml; charset=utf-8")
        root = ET.fromstring(body)
        self.assertEqual((root.tag, root.attrib.get("version")), ("rss", "2.0"))
        ch = root.find("channel")
        self.assertIsNotNone(ch)
        self.assertEqual(ch.findtext("title"), "Morning Brief")
        self.assertEqual(ch.findtext("itunes:block", namespaces=ITUNES_NS), "yes")
        self.assertEqual(ch.findall("item"), [])

        # Add two episodes (mp3 + wav) and verify order, enclosures, durations, pubDate, gzip.
        mp3_bytes = bytes(range(64)) * 4
        wav_bytes = _make_wav_bytes(seconds=2)
        self._write_episode("2026-11-21", wav_bytes, ext="wav", duration=95)
        self._write_episode("2026-11-22", mp3_bytes, ext="mp3", duration=204)

        status, headers, gz_body = self.request("GET", "/podcast.xml", headers={"Accept-Encoding": "gzip"})
        self.assertEqual((status, headers.get("Content-Encoding")), (200, "gzip"))
        xml_bytes = gzip.decompress(gz_body)
        root = ET.fromstring(xml_bytes)
        items = root.findall("channel/item")
        self.assertEqual(len(items), 2)

        first, second = items
        self.assertIn("22 Nov", first.findtext("title"))
        self.assertIn("EU raises the prospect", first.findtext("title"))
        enc1 = first.find("enclosure")
        self.assertIsNotNone(enc1)
        self.assertEqual(enc1.attrib["url"], "https://brief.example/audio/2026-11-22.mp3")
        self.assertEqual(enc1.attrib["length"], str(len(mp3_bytes)))
        self.assertEqual(enc1.attrib["type"], "audio/mpeg")
        self.assertEqual(first.findtext("itunes:duration", namespaces=ITUNES_NS), "03:24")
        self.assertTrue(first.findtext("description"))
        parsed_pub = parsedate_to_datetime(first.findtext("pubDate"))
        self.assertEqual((parsed_pub.year, parsed_pub.month, parsed_pub.day), (2026, 11, 22))

        enc2 = second.find("enclosure")
        self.assertEqual(enc2.attrib["url"], "https://brief.example/audio/2026-11-21.wav")
        self.assertEqual(enc2.attrib["length"], str(len(wav_bytes)))
        self.assertEqual(enc2.attrib["type"], "audio/wav")
        self.assertEqual(second.findtext("itunes:duration", namespaces=ITUNES_NS), "01:35")

    def test_audio_endpoint_full_get_head_range_etag_and_path_traversal(self):
        payload = bytes(i % 256 for i in range(100))
        self._write_episode("2026-11-22", payload, ext="mp3")

        # Full GET
        status, headers, body = self.request("GET", "/audio/2026-11-22.mp3")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Length"], "100")
        self.assertIn("max-age=86400", headers["Cache-Control"])
        etag = headers["ETag"]
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        self.assertEqual(body, payload)

        # HEAD
        status, hhead, bhead = self.request("HEAD", "/audio/2026-11-22.mp3")
        self.assertEqual((status, hhead["Content-Length"], hhead["Accept-Ranges"], bhead), (200, "100", "bytes", b""))

        # Range: bytes=0-15 -> 206 Partial Content
        status, hr, br = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=0-15"})
        self.assertEqual(status, 206)
        self.assertEqual(hr["Content-Range"], "bytes 0-15/100")
        self.assertEqual(hr["Content-Length"], "16")
        self.assertEqual(hr["Accept-Ranges"], "bytes")
        self.assertEqual(br, payload[:16])

        # Open-ended and suffix ranges
        status, hr2, br2 = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=90-"})
        self.assertEqual((status, hr2["Content-Range"], br2), (206, "bytes 90-99/100", payload[90:]))
        status, hr3, br3 = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=-10"})
        self.assertEqual((status, hr3["Content-Range"], br3), (206, "bytes 90-99/100", payload[-10:]))

        # Unsatisfiable range -> 416
        status, h416, b416 = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=500-600"})
        self.assertEqual((status, h416["Content-Range"], b416), (416, "bytes */100", b""))

        # If-None-Match -> 304 Not Modified
        status, _, b304 = self.request("GET", "/audio/2026-11-22.mp3", headers={"If-None-Match": etag})
        self.assertEqual((status, b304), (304, b""))

        # If-Range matches -> 206; mismatched -> 200 full
        status, _, br_ok = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=0-9", "If-Range": etag})
        self.assertEqual((status, br_ok), (206, payload[:10]))
        status, _, full = self.request("GET", "/audio/2026-11-22.mp3", headers={"Range": "bytes=0-9", "If-Range": '"stale"'})
        self.assertEqual((status, full), (200, payload))

        # Strict path traversal & invalid filename rejection -> 404
        for bad in (
            "/audio/../state.json",
            "/audio/%2e%2e/state.json",
            "/audio/2026-11-22.json",
            "/audio/not-a-date.mp3",
            "/audio/2026-02-30.mp3",
            "/audio/2026-11-22.exe",
            "/audio/sub/2026-11-22.mp3",
            "/audio/2020-01-01.mp3",
        ):
            status, _, _ = self.request("GET", bad)
            self.assertEqual(status, 404, bad)

    def test_audio_bar_rendered_only_when_episode_exists_and_allowed_by_csp(self):
        # Before generating audio: neither /2026-11-21 nor /2026-11-22 shows an <audio> bar.
        status, headers, body = self.request("GET", "/2026-11-22")
        self.assertEqual(status, 200)
        self.assertIn("media-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("<audio", body.decode("utf-8"))
        self.assertNotIn('class="audio-bar"', body.decode("utf-8"))

        # Direct render.brief_page backwards compatibility and unsafe URL rejection.
        self.assertNotIn("<audio", render.brief_page(_sample_brief("2026-11-22"), TZ))
        self.assertNotIn("<audio", render.brief_page(_sample_brief("2026-11-22"), TZ, audio_url="javascript:alert(1)"))

        # Generate episode for 2026-11-22 only.
        self._write_episode("2026-11-22", b"ID3fake-mp3-payload")

        status, _, body_22 = self.request("GET", "/2026-11-22")
        html_22 = body_22.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('<section class="audio-bar"', html_22)
        self.assertIn('<audio controls preload="none" src="/audio/2026-11-22.mp3"></audio>', html_22)
        self.assertIn('href="/podcast.xml"', html_22)
        self.assertLess(html_22.index("</header>"), html_22.index('class="audio-bar"'))

        # Home page renders latest brief (2026-11-22) with audio bar too.
        status, _, home_body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn('src="/audio/2026-11-22.mp3"', home_body.decode("utf-8"))

        # 2026-11-21 has no episode, so no <audio> bar.
        status, _, body_21 = self.request("GET", "/2026-11-21")
        self.assertEqual(status, 200)
        self.assertNotIn("<audio", body_21.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
