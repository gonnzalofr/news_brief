import tempfile
import unittest
from pathlib import Path

from brief import config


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
        for bad in ("secret\r\nInjected: 1", "secret\n", "secret\x00", "secret\x7f", "secret-café"):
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


if __name__ == "__main__":
    unittest.main()
