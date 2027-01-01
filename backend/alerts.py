"""Lightweight, zero-extra-dependency Telegram alerting for MediFlow."""
from __future__ import annotations

import logging
import os
import threading
import time

import httpx

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_last_sent: dict[str, float] = {}
DEFAULT_COOLDOWN_SECONDS = 120.0


def is_configured() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip() and os.getenv("TELEGRAM_CHAT_ID", "").strip())


def _post_message(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        httpx.post(
            url,
            json={"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": True},
            timeout=10.0,
        )
    except Exception as exc:
        logger.warning("Telegram alert delivery failed: %s", type(exc).__name__)


def send_telegram_alert(message: str, *, key: str = "general", cooldown: float = DEFAULT_COOLDOWN_SECONDS) -> bool:
    """
    Send a Telegram message in a background thread (non-blocking).
    Applies a per-key cooldown so repeated errors never spam your phone.
    """
    if not is_configured():
        return False
    now = time.monotonic()
    with _lock:
        prev = _last_sent.get(key)
        if prev is not None and (now - prev) < cooldown:
            return False
        _last_sent[key] = now
    thread = threading.Thread(target=_post_message, args=(message,), daemon=True)
    thread.start()
    return True

