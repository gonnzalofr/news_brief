"""The models that write the brief, tried in order: Claude, then Gemini, then OpenAI.

A provider counts as failed when it has no key, the call errors or times out, it declines,
its answer is cut off, or the answer doesn't pass `check`. The next one then gets the same
request. Each provider uses its own official SDK.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Protocol
from urllib.parse import quote, quote_plus

from .config import Config

log = logging.getLogger(__name__)

TIMEOUT = 180.0  # seconds; bounded so worst-case failover across three providers never stalls
_QUERY_SECRET_RE = re.compile(r"([?&](?:api_key|key|token|auth)=)[^&#\s\"'<>]+", re.IGNORECASE)


def _is_structured_secret(secret: str) -> bool:
    low = secret.lower()
    return low.startswith(("http://", "https://", "/"))


def scrub_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Redacts configured keys/tokens (plus URL-encoded variants) and sensitive URL query params."""
    out = text
    needles: set[str] = set()
    for raw in secrets:
        if not isinstance(raw, str):
            continue
        s = raw.strip()
        if not s:
            continue
        if not _is_structured_secret(s) and len(s) < 4:
            continue
        needles.add(s)
        for encoded in (quote(s, safe=""), quote_plus(s)):
            if encoded and encoded != s:
                needles.add(encoded)
    for secret in sorted(needles, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    return _QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)


class ProviderError(Exception):
    pass


class Provider(Protocol):
    label: str  # "Claude", "Gemini", "OpenAI"
    model: str

    def configured(self) -> bool: ...

    def complete(self, system: str, user: str, schema: dict) -> tuple[dict, str]:
        """The parsed JSON answer and the model that actually wrote it."""
        ...


def _parse(text: object, who: str) -> dict:
    if not isinstance(text, str):
        raise ProviderError(f"{who} answered with invalid JSON: expected string, got {type(text).__name__}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{who} answered with invalid JSON: {exc}") from exc


@dataclass
class Claude:
    key: str
    model: str
    effort: str
    label: str = "Claude"

    def configured(self) -> bool:
        return bool(self.key)

    def complete(self, system: str, user: str, schema: dict) -> tuple[dict, str]:
        import anthropic

        client = anthropic.Anthropic(api_key=self.key, timeout=TIMEOUT, max_retries=0)
        try:
            # Streaming keeps a long answer clear of HTTP timeouts. Thinking is adaptive (the
            # model's default); `fallbacks` lets the API rerun a declined request on another
            # Claude model inside the same call.
            with client.beta.messages.stream(
                model=self.model,
                max_tokens=64000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
                system=system,
                messages=[{"role": "user", "content": user}],
            ) as stream:
                message = stream.get_final_message()
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        if message.stop_reason == "refusal":
            raise ProviderError("Claude declined the request")
        if message.stop_reason == "max_tokens":
            raise ProviderError("Claude's answer was cut off at max_tokens")
        if message.stop_reason != "end_turn":
            raise ProviderError(f"Claude stopped unexpectedly: {message.stop_reason}")
        text = "".join(b.text for b in message.content if b.type == "text")
        return _parse(text, "Claude"), message.model


@dataclass
class Gemini:
    key: str
    model: str
    label: str = "Gemini"

    def configured(self) -> bool:
        return bool(self.key)

    def complete(self, system: str, user: str, schema: dict) -> tuple[dict, str]:
        from google import genai
        from google.genai import types

        http_opts: dict[str, object] = {"timeout": int(TIMEOUT * 1000)}
        if hasattr(types, "HttpRetryOptions"):
            http_opts["retry_options"] = types.HttpRetryOptions(attempts=1)
        client = genai.Client(api_key=self.key, http_options=types.HttpOptions(**http_opts))
        try:
            response = client.models.generate_content(
                model=self.model,
                contents=user,
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    response_mime_type="application/json",
                    response_json_schema=schema,
                    max_output_tokens=65536,
                ),
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            feedback = getattr(response, "prompt_feedback", None)
            block_reason = getattr(feedback, "block_reason", None)
            if block_reason is not None:
                raise ProviderError(f"Gemini blocked the prompt: {getattr(block_reason, 'name', block_reason)}")
            raise ProviderError("Gemini returned no candidates")
        reason = getattr(candidates[0], "finish_reason", None)
        reason_name = getattr(reason, "name", str(reason)) if reason is not None else "NONE"
        if reason_name != "STOP":
            raise ProviderError(f"Gemini stopped early: {reason_name}")
        if not response.text:
            raise ProviderError("Gemini returned no text")
        return _parse(response.text, "Gemini"), getattr(response, "model_version", None) or self.model


@dataclass
class OpenAI:
    key: str
    model: str
    label: str = "OpenAI"

    def configured(self) -> bool:
        return bool(self.key)

    def complete(self, system: str, user: str, schema: dict) -> tuple[dict, str]:
        import openai

        client = openai.OpenAI(api_key=self.key, timeout=TIMEOUT, max_retries=0)
        try:
            response = client.responses.create(
                model=self.model,
                instructions=system,
                input=user,
                max_output_tokens=64000,
                text={"format": {"type": "json_schema", "name": "morning_brief", "schema": schema, "strict": True}},
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        if response.status != "completed":
            details = getattr(response, "incomplete_details", None)
            reason = getattr(details, "reason", None)
            suffix = f" ({reason})" if reason else ""
            raise ProviderError(f"OpenAI's answer is {response.status}{suffix}")
        for item in getattr(response, "output", None) or []:
            if getattr(item, "type", None) == "refusal":
                reason = getattr(item, "refusal", "") or "refused"
                raise ProviderError(f"OpenAI declined the request: {reason}")
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    reason = getattr(part, "refusal", "") or "refused"
                    raise ProviderError(f"OpenAI declined the request: {reason}")
        return _parse(response.output_text, "OpenAI"), response.model or self.model


def providers(cfg: Config) -> list[Provider]:
    return [
        Claude(cfg.anthropic_key, cfg.anthropic_model, cfg.anthropic_effort),
        Gemini(cfg.gemini_key, cfg.gemini_model),
        OpenAI(cfg.openai_key, cfg.openai_model),
    ]


@dataclass
class Outcome:
    value: object = None  # what `check` returned for the answer that passed
    writer: str = ""  # "claude-opus-5-5 (Claude)"
    failures: list[str] = field(default_factory=list)


def write(
    chain: list[Provider],
    system: str,
    user: str,
    schema: dict,
    check: Callable[[dict], object],
    *,
    secrets: Iterable[str] = (),
) -> Outcome:
    """Asks each provider in turn until one gives an answer that `check` accepts."""
    out = Outcome()
    known_secrets = [k for p in chain if isinstance(k := getattr(p, "key", None), str) and k]
    known_secrets.extend(secrets)
    for p in chain:
        if not p.configured():
            out.failures.append(f"{p.label}: no API key set")
            continue
        try:
            data, model = p.complete(system, user, schema)
            out.value = check(data)
        except Exception as exc:  # any failure, of any SDK or of the answer, moves on to the next
            detail = scrub_secrets(str(exc), known_secrets)
            log.warning("%s (%s) failed: %s: %s", p.label, p.model, type(exc).__name__, detail)
            out.failures.append(f"{p.label}: {type(exc).__name__}: {detail[:200]}")
            continue
        out.writer = f"{model} ({p.label})"
        log.info("brief written by %s", out.writer)
        return out
    return out
