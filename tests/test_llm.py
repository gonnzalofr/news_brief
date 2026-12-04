import sys
import types as pytypes
import unittest
from dataclasses import dataclass
from unittest import mock

from brief import llm


@dataclass
class Fake:
    label: str
    answer: object = None
    error: Exception | None = None
    key: bool = True
    model: str = "fake-1"
    calls: int = 0

    def configured(self):
        return self.key

    def complete(self, system, user, schema):
        self.calls += 1
        if self.error:
            raise self.error
        return self.answer, self.model


def check(data):
    if not data.get("ok"):
        raise ValueError("not ok")
    return data


class ChainTest(unittest.TestCase):
    def test_first_good_answer_wins(self):
        a, b = Fake("Claude", {"ok": 1}), Fake("Gemini", {"ok": 1})
        out = llm.write([a, b], "s", "u", {}, check)
        self.assertEqual(out.writer, "fake-1 (Claude)")
        self.assertEqual(b.calls, 0)

    def test_falls_through_errors_bad_answers_and_missing_keys(self):
        chain = [Fake("Claude", error=TimeoutError("slow")), Fake("Gemini", {"ok": 0}), Fake("X", key=False), Fake("OpenAI", {"ok": 1})]
        out = llm.write(chain, "s", "u", {}, check)
        self.assertEqual(out.writer, "fake-1 (OpenAI)")
        self.assertEqual(len(out.failures), 3)
        self.assertIn("Claude: TimeoutError", out.failures[0])
        self.assertIn("Gemini: ValueError", out.failures[1])
        self.assertIn("no API key", out.failures[2])
        self.assertEqual(chain[2].calls, 0)

    def test_all_failing_gives_no_value(self):
        out = llm.write([Fake("Claude", error=RuntimeError("down"))], "s", "u", {}, check)
        self.assertIsNone(out.value)
        self.assertEqual(out.writer, "")

    def test_providers_are_in_order_claude_gemini_openai(self):
        from tests.helpers import cfg

        self.assertEqual([p.label for p in llm.providers(cfg())], ["Claude", "Gemini", "OpenAI"])

    def test_timeout_is_bounded(self):
        self.assertLessEqual(llm.TIMEOUT, 180.0)


class ScrubSecretsTest(unittest.TestCase):
    def test_scrub_secrets_redacts_keys_and_query_params(self):
        text = (
            "HTTP 401 for key sk-ant-secret-123 at "
            "https://api.example/v1?key=AIzaSecret99&api_key=oa_tok&token=ntfy_tk&auth=bearer99&foo=bar"
        )
        scrubbed = llm.scrub_secrets(text, ["sk-ant-secret-123", "", "   "])
        self.assertNotIn("sk-ant-secret-123", scrubbed)
        self.assertNotIn("AIzaSecret99", scrubbed)
        self.assertNotIn("oa_tok", scrubbed)
        self.assertNotIn("ntfy_tk", scrubbed)
        self.assertNotIn("bearer99", scrubbed)
        self.assertIn("foo=bar", scrubbed)
        self.assertIn("[REDACTED]", scrubbed)

    def test_scrub_secrets_handles_url_encoded_variants_and_short_guard(self):
        secret = "tok+a/b=c"
        text = "raw tok+a/b=c quoted tok%2Ba%2Fb%3Dc plus tok%2Ba%2Fb%3Dc ValueError /ok"
        scrubbed = llm.scrub_secrets(text, [secret, "Err", "/ok"])
        self.assertNotIn("tok+a/b=c", scrubbed)
        self.assertNotIn("tok%2Ba%2Fb%3Dc", scrubbed)
        # Bare <4-char secret "Err" must not mangle "ValueError", while path segment "/ok" IS scrubbed.
        self.assertIn("ValueError", scrubbed)
        self.assertNotIn("/ok", scrubbed)

    def test_parse_rejects_non_string_input(self):
        for bad in (None, 123, ["a"]):
            with self.subTest(bad=bad):
                with self.assertRaises(llm.ProviderError):
                    llm._parse(bad, "Test")

    def test_write_scrubs_provider_keys_and_urls_from_failures_and_logs(self):
        secret = "sk-very-secret-key-98765"

        @dataclass
        class LeakyProvider:
            key: str
            label: str = "Claude"
            model: str = "claude-test"

            def configured(self):
                return True

            def complete(self, system, user, schema):
                raise RuntimeError(f"auth failed for {self.key} at https://api.example?key=AIzaLeak")

        with self.assertLogs("brief.llm", level="WARNING") as cm:
            out = llm.write([LeakyProvider(secret)], "s", "u", {}, check)
        self.assertEqual(len(out.failures), 1)
        self.assertNotIn(secret, out.failures[0])
        self.assertNotIn("AIzaLeak", out.failures[0])
        for line in cm.output:
            self.assertNotIn(secret, line)
            self.assertNotIn("AIzaLeak", line)


class ParseTest(unittest.TestCase):
    def test_parse_valid_and_invalid_json(self):
        self.assertEqual(llm._parse('{"stories": []}', "Test"), {"stories": []})
        with self.assertRaises(llm.ProviderError) as ctx:
            llm._parse("{bad json", "Test")
        self.assertIn("Test answered with invalid JSON", str(ctx.exception))


class ProviderAdapterTest(unittest.TestCase):
    def test_claude_complete_uses_zero_retries_checks_stop_reason_and_closes(self):
        created = []

        def make_module(stop_reason="end_turn", text='{"ok": 1}', model="claude-real"):
            mod = pytypes.ModuleType("anthropic")

            class FakeClient:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.closed = False
                    created.append(self)
                    self.beta = pytypes.SimpleNamespace(messages=pytypes.SimpleNamespace(stream=self._stream))

                def _stream(self, **kwargs):
                    msg = pytypes.SimpleNamespace(
                        stop_reason=stop_reason,
                        model=model,
                        content=[pytypes.SimpleNamespace(type="text", text=text)],
                    )

                    class _CM:
                        def __enter__(self_cm):
                            return pytypes.SimpleNamespace(get_final_message=lambda: msg)

                        def __exit__(self_cm, *args):
                            return False

                    return _CM()

                def close(self):
                    self.closed = True

            mod.Anthropic = FakeClient
            return mod

        provider = llm.Claude("sk-ant", "claude-m", "medium")
        with mock.patch.dict(sys.modules, {"anthropic": make_module()}):
            data, model = provider.complete("sys", "usr", {"type": "object"})
        self.assertEqual((data, model), ({"ok": 1}, "claude-real"))
        self.assertEqual(created[-1].kwargs["max_retries"], 0)
        self.assertEqual(created[-1].kwargs["timeout"], llm.TIMEOUT)
        self.assertTrue(created[-1].closed)

        for bad_reason in ("refusal", "max_tokens", "pause_turn", "stop_sequence", None):
            with self.subTest(stop_reason=bad_reason):
                with mock.patch.dict(sys.modules, {"anthropic": make_module(stop_reason=bad_reason)}):
                    with self.assertRaises(llm.ProviderError):
                        provider.complete("sys", "usr", {"type": "object"})
                self.assertTrue(created[-1].closed)

    def test_gemini_complete_config_finish_reason_block_reason_model_version_and_close(self):
        created = []

        def make_modules(response):
            google_mod = pytypes.ModuleType("google")
            genai_mod = pytypes.ModuleType("google.genai")
            types_mod = pytypes.ModuleType("google.genai.types")

            class HttpRetryOptions:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

            class HttpOptions:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

            class GenerateContentConfig:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

            types_mod.HttpRetryOptions = HttpRetryOptions
            types_mod.HttpOptions = HttpOptions
            types_mod.GenerateContentConfig = GenerateContentConfig

            class FakeClient:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.closed = False
                    self.gen_kwargs = None
                    created.append(self)
                    self.models = pytypes.SimpleNamespace(generate_content=self._gen)

                def _gen(self, **kwargs):
                    self.gen_kwargs = kwargs
                    return response

                def close(self):
                    self.closed = True

            genai_mod.Client = FakeClient
            genai_mod.types = types_mod
            google_mod.genai = genai_mod
            return {"google": google_mod, "google.genai": genai_mod, "google.genai.types": types_mod}

        stop_enum = pytypes.SimpleNamespace(name="STOP")
        ok_resp = pytypes.SimpleNamespace(
            candidates=[pytypes.SimpleNamespace(finish_reason=stop_enum)],
            text='{"ok": 1}',
            model_version="gemini-3.7-flash-001",
            prompt_feedback=None,
        )
        provider = llm.Gemini("AIza-key", "gemini-3.7-flash")
        with mock.patch.dict(sys.modules, make_modules(ok_resp)):
            data, model = provider.complete("sys", "usr", {"type": "object"})
        self.assertEqual((data, model), ({"ok": 1}, "gemini-3.7-flash-001"))
        self.assertTrue(created[-1].closed)
        self.assertEqual(created[-1].gen_kwargs["config"].kwargs["max_output_tokens"], 65536)
        self.assertEqual(created[-1].kwargs["http_options"].kwargs["retry_options"].kwargs["attempts"], 1)

        # Rejects FINISH_REASON_UNSPECIFIED and MAX_TOKENS.
        for bad_name in ("FINISH_REASON_UNSPECIFIED", "MAX_TOKENS", "SAFETY"):
            resp = pytypes.SimpleNamespace(
                candidates=[pytypes.SimpleNamespace(finish_reason=pytypes.SimpleNamespace(name=bad_name))],
                text='{"ok": 1}',
                model_version=None,
                prompt_feedback=None,
            )
            with self.subTest(finish_reason=bad_name):
                with mock.patch.dict(sys.modules, make_modules(resp)):
                    with self.assertRaises(llm.ProviderError) as ctx:
                        provider.complete("sys", "usr", {"type": "object"})
                self.assertIn(bad_name, str(ctx.exception))
                self.assertTrue(created[-1].closed)

        # Surfaces prompt_feedback.block_reason when candidates is empty.
        blocked_resp = pytypes.SimpleNamespace(
            candidates=[],
            text="",
            model_version=None,
            prompt_feedback=pytypes.SimpleNamespace(block_reason=pytypes.SimpleNamespace(name="PROHIBITED_CONTENT")),
        )
        with mock.patch.dict(sys.modules, make_modules(blocked_resp)):
            with self.assertRaises(llm.ProviderError) as ctx:
                provider.complete("sys", "usr", {"type": "object"})
        self.assertIn("PROHIBITED_CONTENT", str(ctx.exception))
        self.assertTrue(created[-1].closed)

    def test_openai_complete_zero_retries_refusal_incomplete_reason_and_close(self):
        created = []

        def make_module(response):
            mod = pytypes.ModuleType("openai")

            class FakeClient:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.closed = False
                    created.append(self)
                    self.responses = pytypes.SimpleNamespace(create=lambda **kw: response)

                def close(self):
                    self.closed = True

            mod.OpenAI = FakeClient
            return mod

        provider = llm.OpenAI("sk-oa", "gpt-5.4-mini")
        ok_resp = pytypes.SimpleNamespace(
            status="completed",
            output=[pytypes.SimpleNamespace(type="message", content=[pytypes.SimpleNamespace(type="output_text", text='{"ok": 1}')])],
            output_text='{"ok": 1}',
            model="gpt-5.4-mini-2026",
            incomplete_details=None,
        )
        with mock.patch.dict(sys.modules, {"openai": make_module(ok_resp)}):
            data, model = provider.complete("sys", "usr", {"type": "object"})
        self.assertEqual((data, model), ({"ok": 1}, "gpt-5.4-mini-2026"))
        self.assertEqual(created[-1].kwargs["max_retries"], 0)
        self.assertEqual(created[-1].kwargs["timeout"], llm.TIMEOUT)
        self.assertTrue(created[-1].closed)

        # Detects refusal even when status == "completed" (both top-level and nested in message.content).
        for refusal_output in (
            [pytypes.SimpleNamespace(type="refusal", refusal="policy")],
            [pytypes.SimpleNamespace(type="message", content=[pytypes.SimpleNamespace(type="refusal", refusal="cannot comply")])],
        ):
            ref_resp = pytypes.SimpleNamespace(
                status="completed",
                output=refusal_output,
                output_text="",
                model="gpt-5.4-mini",
                incomplete_details=None,
            )
            with mock.patch.dict(sys.modules, {"openai": make_module(ref_resp)}):
                with self.assertRaises(llm.ProviderError) as ctx:
                    provider.complete("sys", "usr", {"type": "object"})
            self.assertIn("declined", str(ctx.exception))
            self.assertTrue(created[-1].closed)

        # Surfaces incomplete_details.reason when status != "completed".
        inc_resp = pytypes.SimpleNamespace(
            status="incomplete",
            output=[],
            output_text="",
            model="gpt-5.4-mini",
            incomplete_details=pytypes.SimpleNamespace(reason="max_output_tokens"),
        )
        with mock.patch.dict(sys.modules, {"openai": make_module(inc_resp)}):
            with self.assertRaises(llm.ProviderError) as ctx:
                provider.complete("sys", "usr", {"type": "object"})
        self.assertIn("max_output_tokens", str(ctx.exception))
        self.assertTrue(created[-1].closed)


if __name__ == "__main__":
    unittest.main()
