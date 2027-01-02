from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from backend import config
from backend.prompts import JSON_REPAIR_SYSTEM_PROMPT

T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger(__name__)


def _safe_provider_error_summary(exc: Exception, cfg: dict[str, Any]) -> str:
    """Return a short key-redacted HTTP/provider error summary safe for logs."""
    msg = str(exc or "").strip().replace("\n", " ")
    secret = str(cfg.get("api_key") or "").strip()
    if secret:
        msg = msg.replace(secret, "<REDACTED>")
    return msg[:220]


Job = TypeVar("Job")
Result = TypeVar("Result")

# Shared by sessions, single-batch retries and the legacy endpoint. No database
# transaction is held while waiting for a worker or for the provider.
MAX_INLINE_RETRY_SECONDS = 2.0
MAX_RATE_LIMIT_WAIT_SECONDS = 120.0
MAX_SCHEDULED_RATE_RETRIES = 6
_workers = ThreadPoolExecutor(max_workers=config.AI_MAX_CONCURRENCY, thread_name_prefix="mediflow-ai")


def ordered_jobs(fn: Callable[[Job], Result], jobs: Iterable[Job]) -> list[Result]:
    job_list = list(jobs)
    if not job_list:
        return []
    outcomes: list[Future[Result]] = [Future() for _ in job_list]
    timers: list[threading.Timer] = []
    lock = threading.Lock()
    cancelled = threading.Event()

    def submit_job(idx: int, job: Job, retries: int) -> None:
        if cancelled.is_set():
            return
        fut = _workers.submit(fn, job)

        def on_done(done_fut: Future[Result]) -> None:
            if cancelled.is_set() or outcomes[idx].done():
                return
            exc = done_fut.exception()
            if (
                isinstance(exc, AIExtractionError)
                and exc.retryable
                and exc.retry_after_seconds is not None
                and 0 < exc.retry_after_seconds <= MAX_RATE_LIMIT_WAIT_SECONDS
                and retries < MAX_SCHEDULED_RATE_RETRIES
            ):
                # Wait off the worker pool so other jobs can run during provider rate limits.
                timer = threading.Timer(exc.retry_after_seconds, submit_job, args=(idx, job, retries + 1))
                timer.daemon = True
                with lock:
                    timers.append(timer)
                timer.start()
                return
            if exc is not None:
                outcomes[idx].set_exception(exc)
            else:
                outcomes[idx].set_result(done_fut.result())

        fut.add_done_callback(on_done)

    for idx, job in enumerate(job_list):
        submit_job(idx, job, 0)
    try:
        return [future.result() for future in outcomes]
    finally:
        cancelled.set()
        with lock:
            for t in timers:
                t.cancel()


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

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        raw_text: str | None = None,
        http_status: int | None = None,
        finish_reason: str | None = None,
        attempt_count: int | None = None,
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.raw_text = raw_text
        self.http_status = http_status
        self.finish_reason = finish_reason
        self.attempt_count = attempt_count
        self.retry_after_seconds = retry_after_seconds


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


def _is_gemini_3_or_newer(model: str) -> bool:
    m = (model or "").strip().lower()
    match = re.match(r"^gemini-(\d+)(?:\.(\d+))?", m)
    return bool(match and int(match.group(1)) >= 3)


def _is_daily_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("per day", "perday", "rpd", "daily quota", "requests per day"))


def _generation_options(cfg: dict[str, Any], max_tokens: int, *, effort_override: str | None = None) -> dict[str, Any]:
    if cfg.get("provider") == "nvidia":
        return {"max_tokens": max_tokens, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    if cfg.get("provider") == "zai":
        # The vision Flash endpoint uses max_tokens and prompt-directed JSON.
        return {"max_tokens": max_tokens, "extra_body": {"thinking": {"type": "disabled"}}}
    if cfg.get("provider") == "gemini":
        model = str(cfg.get("model", ""))
        opts: dict[str, Any] = {"response_format": {"type": "json_object"}, "max_tokens": max_tokens}
        # Default to "medium" thinking on Flash for accuracy.
        # Gemini 3.x (including gemini-3.8-flash) only accepts "low"|"medium"|"high" (not "none"/"minimal")
        # and deprecates temperature/top_p/top_k.
        if "flash" in model.lower():
            effort = (effort_override if effort_override is not None else os.getenv("GEMINI_REASONING_EFFORT", "medium")).strip().lower()
            if _is_gemini_3_or_newer(model):
                if effort in ("none", "minimal"):
                    effort = "low"
                if effort in ("low", "medium", "high"):
                    opts["reasoning_effort"] = effort
            elif effort and effort != "default":
                opts["reasoning_effort"] = effort
        return opts
    options = {"response_format": {"type": "json_object"}, "max_completion_tokens": max_tokens}
    if cfg.get("provider") == "groq" and cfg["model"] == "qwen/qwen3.8-27b":
        options["reasoning_effort"] = "none"
    return options


def _temperature_kwargs(cfg: dict[str, Any], value: float) -> dict[str, float]:
    # Gemini 3.x deprecates temperature; omit it on Gemini 3+ requests.
    if cfg.get("provider") == "gemini" and _is_gemini_3_or_newer(str(cfg.get("model", ""))):
        return {}
    return {"temperature": value}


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
    last_status: int | None = None
    last_finish: str | None = None
    attempt = 0
    retried_truncation = False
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
                **_temperature_kwargs(cfg, temperature),
                **gen_opts,
                stream=False,
            )
            choice = response.choices[0] if response.choices else None
            content = choice.message.content if choice and choice.message else None
            last_finish = getattr(choice, "finish_reason", None) if choice else None
            if last_finish == "length":
                # Auto-retry truncation once on Gemini:
                # - Gemini 3.x: drop to "low" (never "none") or raise cap up to 65536.
                # - Gemini 2.5: drop thinking ("none") or raise cap up to 24576.
                if not retried_truncation and cfg.get("provider") == "gemini":
                    if _is_gemini_3_or_newer(model):
                        if gen_opts.get("reasoning_effort") in ("medium", "high"):
                            retried_truncation = True
                            effort_override = "low"
                            continue
                        if max_retries > 0 and max_tokens < 65536:
                            retried_truncation = True
                            max_tokens = min(65536, max_tokens * 2)
                            continue
                    else:
                        if gen_opts.get("reasoning_effort") not in (None, "none"):
                            retried_truncation = True
                            effort_override = "none"
                            continue
                        if max_retries > 0 and max_tokens < 24576:
                            retried_truncation = True
                            max_tokens = min(24576, max_tokens * 2)
                            continue
                setting = {"zai": "ZAI_MAX_COMPLETION_TOKENS", "nvidia": "NVIDIA_MAX_COMPLETION_TOKENS", "gemini": "GEMINI_MAX_COMPLETION_TOKENS"}.get(
                    cfg.get("provider"), "AI_MAX_COMPLETION_TOKENS"
                )
                raise AIExtractionError(
                    f"Output truncated. Check {setting} and provider limits.",
                    retryable=False,
                    raw_text=content,
                    finish_reason="length",
                    attempt_count=attempt + 1,
                )
            if not content:
                raise AIExtractionError(
                    f"Empty AI response during {stage_label}.",
                    retryable=True,
                    finish_reason=last_finish,
                    attempt_count=attempt + 1,
                )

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
                "finish_reason": last_finish,
                "raw_json": parsed_json,
            }
            return validated, meta
        except (ValidationError, json.JSONDecodeError, AIExtractionError) as exc:
            if isinstance(exc, AIExtractionError) and not exc.retryable:
                raise
            last_exc = exc
            if attempt < max_retries:
                time.sleep(min(MAX_INLINE_RETRY_SECONDS, 0.8 * (2 ** attempt)))
                attempt += 1
                continue
            break
        except Exception as exc:
            last_exc = exc
            status = getattr(exc, "status_code", None)
            last_status = int(status) if isinstance(status, int) else last_status
            logger.warning(
                "AI error on %s attempt %d/%d (%s, model=%s, HTTP=%s): %s",
                stage_label,
                attempt + 1,
                max_retries + 1,
                type(exc).__name__,
                model,
                last_status,
                _safe_provider_error_summary(exc, cfg),
            )
            otpm_limit = _extract_otpm_limit(exc)
            if otpm_limit and max_tokens > otpm_limit and attempt < max_retries:
                # Groq rejected the request because max_completion_tokens exceeded OTPM; clamp and retry immediately.
                max_tokens = max(1, otpm_limit - 50)
                attempt += 1
                continue
            is_rl = _is_rate_limit_error(exc)
            if isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 429):
                raise AIExtractionError(
                    f"Provider rejected {stage_label} (HTTP {status}). Check model, credentials and request limits.",
                    retryable=False,
                    http_status=last_status,
                    attempt_count=attempt + 1,
                ) from exc
            if is_rl:
                if _is_daily_quota_error(exc):
                    raise AIExtractionError(
                        "Daily free-tier API quota reached. Retry after quota reset; MediFlow will not switch to a paid model.",
                        retryable=False,
                        http_status=last_status or 429,
                        attempt_count=attempt + 1,
                    ) from exc
                suggested = _extract_retry_after_seconds(exc)
                if suggested is not None and suggested > MAX_RATE_LIMIT_WAIT_SECONDS:
                    raise AIExtractionError(
                        f"Provider rate limit. Retry in {suggested:.0f} seconds.",
                        retryable=True,
                        http_status=last_status or 429,
                        attempt_count=attempt + 1,
                    ) from exc
                delay = (suggested + 0.5) if suggested is not None else min(MAX_RATE_LIMIT_WAIT_SECONDS, 12.0 * (attempt + 1))
                # Never sleep for tens of seconds while holding a worker thread.
                if delay > MAX_INLINE_RETRY_SECONDS:
                    raise AIExtractionError(
                        f"Provider rate limit reached during {stage_label}. Retry scheduled in {delay:.0f}s.",
                        retryable=True,
                        http_status=last_status or 429,
                        attempt_count=attempt + 1,
                        retry_after_seconds=delay,
                    ) from exc
                if attempt < max_retries:
                    time.sleep(delay)
                    attempt += 1
                    continue
                break
            if attempt < max_retries:
                time.sleep(min(MAX_INLINE_RETRY_SECONDS, 1.0 * (2 ** attempt)))
                attempt += 1
                continue
            break

    # Exceptions may contain API keys or the full request, including invoice images.
    reason = str(last_exc) if isinstance(last_exc, AIExtractionError) else type(last_exc).__name__
    if last_exc and _is_rate_limit_error(last_exc):
        reason = "provider rate limit reached"
    elif last_status is not None and not isinstance(last_exc, AIExtractionError):
        reason = f"{reason}, HTTP {last_status}"
    detail = f"{stage_label} failed after {attempt + 1} attempt(s) ({reason})."
    raise AIExtractionError(
        detail,
        retryable=True,
        raw_text=last_raw,
        http_status=last_status,
        finish_reason=last_finish,
        attempt_count=attempt + 1,
    ) from last_exc


def _repair_json(client: Any, cfg: dict[str, Any], broken_text: str, max_tokens: int) -> dict[str, Any]:
    response = client.chat.completions.create(
        model=str(cfg["model"]),
        messages=[
            {"role": "system", "content": JSON_REPAIR_SYSTEM_PROMPT},
            {"role": "user", "content": f"Fix this JSON syntax only:\n\n{broken_text}"},
        ],
        **_temperature_kwargs(cfg, 0.0),
        **_generation_options(cfg, max_tokens),
        stream=False,
    )
    choice = response.choices[0] if response.choices else None
    if getattr(choice, "finish_reason", None) == "length":
        raise AIExtractionError("JSON repair output truncated.", retryable=False)
    content = (choice.message.content if choice and choice.message else "") or ""
    return json.loads(_strip_json_fences(content))

