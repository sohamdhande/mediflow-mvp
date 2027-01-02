from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from backend import config
from backend.prompts import JSON_REPAIR_SYSTEM_PROMPT

T = TypeVar("T", bound=BaseModel)


Job = TypeVar("Job")
Result = TypeVar("Result")

# Shared by sessions, single-batch retries and the legacy endpoint. No database
# transaction is held while waiting for a worker or for the provider.
_workers = ThreadPoolExecutor(max_workers=config.AI_MAX_CONCURRENCY, thread_name_prefix="mediflow-ai")


def ordered_jobs(fn: Callable[[Job], Result], jobs: Iterable[Job]) -> list[Result]:
    futures = [_workers.submit(fn, job) for job in jobs]
    try:
        return [future.result() for future in futures]
    finally:
        # Never close the shared HTTP client under a still-running request.
        for future in futures:
            future.cancel()
        if futures:
            wait(futures)


@contextmanager
def client_scope(client: Any = None, cfg: dict[str, Any] | None = None) -> Iterator[tuple[Any, dict[str, Any]]]:
    if client is not None and cfg is not None:
        yield client, cfg
        return
    client, cfg = make_client(cfg) if cfg is not None else make_client()
    try:
        yield client, cfg
    finally:
        close = getattr(client, "close", None)
        if close:
            close()


class AIExtractionError(RuntimeError):
    """Structured error raised when an AI stage fails after retries."""

    def __init__(self, message: str, *, retryable: bool = True, raw_text: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.raw_text = raw_text


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def make_client(settings: dict[str, Any] | None = None) -> tuple[Any, dict[str, Any]]:
    cfg = settings or config.get_ai_settings()
    if cfg["provider"] not in config.AI_PROVIDERS:
        raise HTTPException(status_code=500, detail=str(cfg["missing_message"]))
    if not config.has_real_api_key(cfg.get("api_key")):
        raise HTTPException(status_code=503, detail=str(cfg["missing_message"]))
    from openai import OpenAI

    kwargs: dict[str, Any] = {
        "api_key": str(cfg["api_key"]).strip(),
        "timeout": float(cfg["timeout"]),
        "max_retries": 0,  # We manage exponential backoff explicitly for better logging/control.
    }
    if cfg.get("base_url"):
        kwargs["base_url"] = str(cfg["base_url"])
    return OpenAI(**kwargs), cfg


def _is_rate_limit_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return getattr(exc, "status_code", None) == 429 or "ratelimit" in name or "429" in msg or "rate limit" in msg


def _extract_retry_after_seconds(exc: Exception) -> float | None:
    """Parse exact wait time from Groq/OpenAI 429 headers or error message."""
    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None) or {}
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra:
            try:
                return max(1.0, float(ra))
            except (TypeError, ValueError):
                pass
    msg = str(exc)
    m_sec = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s\b", msg, re.IGNORECASE)
    if m_sec:
        return max(1.0, float(m_sec.group(1)))
    m_ms = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*ms\b", msg, re.IGNORECASE)
    if m_ms:
        return max(1.0, float(m_ms.group(1)) / 1000.0)
    return None


def _extract_otpm_limit(exc: Exception) -> int | None:
    """Parse output-token-per-minute limit from Groq's 'Request too large ... OTPM: Limit X' error."""
    m = re.search(r"output tokens per minute.*?Limit\s+(\d+)", str(exc), re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def _generation_options(cfg: dict[str, Any], max_tokens: int, *, effort_override: str | None = None) -> dict[str, Any]:
    if cfg.get("provider") == "nvidia":
        return {"max_tokens": max_tokens, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    if cfg.get("provider") == "zai":
        # The vision Flash endpoint uses max_tokens and prompt-directed JSON.
        return {"max_tokens": max_tokens, "extra_body": {"thinking": {"type": "disabled"}}}
    if cfg.get("provider") == "gemini":
        opts: dict[str, Any] = {"response_format": {"type": "json_object"}, "max_tokens": max_tokens}
        # Default to "medium" thinking on Flash for accuracy; override via GEMINI_REASONING_EFFORT ("none"|"low"|"medium"|"high"|"default").
        if "flash" in str(cfg.get("model", "")).lower():
            effort = (effort_override if effort_override is not None else os.getenv("GEMINI_REASONING_EFFORT", "medium")).strip().lower()
            if effort and effort != "default":
                opts["reasoning_effort"] = effort
        return opts
    options = {"response_format": {"type": "json_object"}, "max_completion_tokens": max_tokens}
    if cfg.get("provider") == "groq" and cfg["model"] == "qwen/qwen3.8-27b":
        options["reasoning_effort"] = "none"
    return options


def call_json_completion(
    client: Any,
    cfg: dict[str, Any],
    *,
    system_prompt: str,
    user_content: list[dict[str, Any]] | str,
    schema_cls: type[T],
    stage_label: str = "extraction",
    max_tokens_override: int | None = None,
) -> tuple[T, dict[str, Any]]:
    max_retries = int(cfg.get("max_retries", 2))
    model = str(cfg["model"])
    temperature = float(cfg.get("temperature", 0.1))
    max_tokens = int(max_tokens_override or cfg.get("max_completion_tokens", 950))

    last_exc: Exception | None = None
    last_raw: str | None = None
    attempt = 0
    effort_override: str | None = cfg.get("effort_override")

    while True:
        try:
            gen_opts = _generation_options(cfg, max_tokens, effort_override=effort_override)
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                temperature=temperature,
                **gen_opts,
                stream=False,
            )
            choice = response.choices[0] if response.choices else None
            content = choice.message.content if choice and choice.message else None
            if getattr(choice, "finish_reason", None) == "length":
                # On Gemini Flash with thinking enabled, retry once without thinking before failing.
                if cfg.get("provider") == "gemini" and gen_opts.get("reasoning_effort") not in (None, "none"):
                    effort_override = "none"
                    continue
                setting = {"zai": "ZAI_MAX_COMPLETION_TOKENS", "nvidia": "NVIDIA_MAX_COMPLETION_TOKENS", "gemini": "GEMINI_MAX_COMPLETION_TOKENS"}.get(
                    cfg.get("provider"), "AI_MAX_COMPLETION_TOKENS"
                )
                raise AIExtractionError(f"Output truncated. Check {setting} and provider limits.", retryable=False, raw_text=content)
            if not content:
                raise AIExtractionError(f"Empty AI response during {stage_label}.", retryable=True)

            last_raw = content
            cleaned = _strip_json_fences(content)
            try:
                parsed_json = json.loads(cleaned)
            except json.JSONDecodeError:
                if cfg.get("disable_repair"):
                    raise
                # One targeted repair pass without inventing data.
                parsed_json = _repair_json(client, cfg, cleaned, max_tokens)

            validated = schema_cls.model_validate(parsed_json)
            if hasattr(validated, "pages") and isinstance(user_content, list):
                count = sum(part.get("type") == "image_url" for part in user_content)
                if sorted(page.photo_index for page in validated.pages) != list(range(1, count + 1)):
                    raise AIExtractionError("AI returned missing or duplicate image labels.")
            usage = getattr(response, "usage", None)
            meta = {
                "provider": str(cfg.get("provider", "")),
                "model": model,
                "attempt_count": attempt + 1,
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
                "finish_reason": getattr(choice, "finish_reason", None) if choice else None,
                "raw_json": parsed_json,
            }
            return validated, meta
        except (ValidationError, json.JSONDecodeError, AIExtractionError) as exc:
            if isinstance(exc, AIExtractionError) and not exc.retryable:
                raise
            last_exc = exc
            if attempt < max_retries:
                time.sleep(min(8.0, 0.8 * (2 ** attempt)))
                attempt += 1
                continue
            break
        except Exception as exc:
            last_exc = exc
            otpm_limit = _extract_otpm_limit(exc)
            if otpm_limit and max_tokens > otpm_limit and attempt < max_retries:
                # Groq rejected the request because max_completion_tokens exceeded OTPM; clamp and retry immediately.
                max_tokens = max(1, otpm_limit - 50)
                attempt += 1
                continue
            is_rl = _is_rate_limit_error(exc)
            status = getattr(exc, "status_code", None)
            if isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 429):
                raise AIExtractionError(f"Provider rejected {stage_label} (HTTP {status}). Check model, credentials and request limits.", retryable=False) from exc
            if attempt < max_retries:
                if is_rl:
                    suggested = _extract_retry_after_seconds(exc)
                    if suggested is not None and suggested > 75:
                        raise AIExtractionError(f"Provider rate limit. Retry in {suggested:.0f} seconds.") from exc
                    delay = (suggested + 0.5) if suggested is not None else min(75.0, 12.0 * (attempt + 1))
                else:
                    delay = min(15.0, 1.0 * (2 ** attempt))
                time.sleep(delay)
                attempt += 1
                continue
            break

    # Exceptions may contain API keys or the full request, including invoice images.
    reason = str(last_exc) if isinstance(last_exc, AIExtractionError) else type(last_exc).__name__
    if last_exc and _is_rate_limit_error(last_exc):
        reason = "provider rate limit reached"
    detail = f"{stage_label} failed after {attempt + 1} attempt(s) ({reason})."
    raise AIExtractionError(detail, retryable=True, raw_text=last_raw) from last_exc


def _repair_json(client: Any, cfg: dict[str, Any], broken_text: str, max_tokens: int) -> dict[str, Any]:
    response = client.chat.completions.create(
        model=str(cfg["model"]),
        messages=[
            {"role": "system", "content": JSON_REPAIR_SYSTEM_PROMPT},
            {"role": "user", "content": f"Fix this JSON syntax only:\n\n{broken_text}"},
        ],
        temperature=0.0,
        **_generation_options(cfg, max_tokens),
        stream=False,
    )
    choice = response.choices[0] if response.choices else None
    if getattr(choice, "finish_reason", None) == "length":
        raise AIExtractionError("JSON repair output truncated.", retryable=False)
    content = (choice.message.content if choice and choice.message else "") or ""
    return json.loads(_strip_json_fences(content))

