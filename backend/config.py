from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

APP_VERSION = "0.6.0"
ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT / "frontend"
TEMPLATES_DIR = ROOT / "templates"
MIGRATIONS_DIR = ROOT / "migrations"

DATA_DIR = Path(os.getenv("MEDIFLOW_DATA_DIR", str(ROOT / "data"))).resolve()
DB_PATH = Path(os.getenv("MEDIFLOW_DB_PATH", str(DATA_DIR / "mediflow.db"))).resolve()
PHOTOS_DIR = DATA_DIR / "photos"
ORIGINALS_DIR = PHOTOS_DIR / "originals"
ENHANCED_DIR = PHOTOS_DIR / "enhanced"
EXPORTS_DIR = DATA_DIR / "exports"

MAX_INVOICE_PAGES = max(1, int(os.getenv("MAX_INVOICE_PAGES", "20")))
MAX_SESSION_PHOTOS = max(MAX_INVOICE_PAGES, int(os.getenv("MAX_SESSION_PHOTOS", "40")))
IMAGES_PER_REQUEST = min(3, max(1, int(os.getenv("AI_IMAGES_PER_REQUEST", "3"))))
AI_MAX_CONCURRENCY = min(6, max(1, int(os.getenv("AI_MAX_CONCURRENCY", "2"))))
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(12 * 1024 * 1024)))
MAX_TOTAL_UPLOAD_BYTES = int(os.getenv("MAX_TOTAL_UPLOAD_BYTES", str(180 * 1024 * 1024)))
MAX_IMAGE_PIXELS = 30_000_000
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp"}
AI_PROVIDERS = {"groq", "openai", "zai", "nvidia", "gemini"}
PLACEHOLDER_KEY_PREFIXES = ("replace_with_", "your_")


def ensure_data_dirs() -> None:
    for directory in (DATA_DIR, PHOTOS_DIR, ORIGINALS_DIR, ENHANCED_DIR, EXPORTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def get_ai_settings() -> dict[str, object]:
    provider = os.getenv("AI_PROVIDER", "groq").strip().lower()
    if provider == "groq":
        api_key = os.getenv("GROQ_API_KEY")
        model = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
        base_url = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
        missing_msg = "AI is not configured. Add GROQ_API_KEY to the backend .env file, then restart the server."
    elif provider == "zai":
        api_key = os.getenv("ZAI_API_KEY")
        # Keep the opt-in free provider pinned to Flash. FlashX is a separate paid model.
        model = "glm-4.6v-flash"
        base_url = "https://api.z.ai/api/paas/v4/"
        missing_msg = "Add a Standard API key as ZAI_API_KEY to the backend .env file, then restart the server."
    elif provider == "nvidia":
        api_key = os.getenv("NVIDIA_API_KEY")
        model = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
        base_url = "https://integrate.api.nvidia.com/v1/"
        missing_msg = "Set NVIDIA_API_KEY in the backend .env for synthetic prototype scans only."
    elif provider == "gemini":
        api_key = os.getenv("GEMINI_API_KEY")
        model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
        base_url = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
        missing_msg = "AI is not configured. Add GEMINI_API_KEY to the backend .env file, then restart the server."
    elif provider == "openai":
        api_key = os.getenv("OPENAI_API_KEY")
        model = os.getenv("OPENAI_MODEL", "gpt-4o")
        base_url = os.getenv("OPENAI_BASE_URL") or ""
        missing_msg = "AI is not configured. Add OPENAI_API_KEY to the backend .env file, then restart the server."
    else:
        api_key = None
        model = None
        base_url = ""
        missing_msg = "AI_PROVIDER must be groq, zai, nvidia, gemini, or openai."
    # Avoid inheriting a small Groq output budget on a different service.
    token_setting = {
        "zai": "ZAI_MAX_COMPLETION_TOKENS",
        "nvidia": "NVIDIA_MAX_COMPLETION_TOKENS",
        "gemini": "GEMINI_MAX_COMPLETION_TOKENS",
    }
    images_per_request = 1 if provider == "gemini" else IMAGES_PER_REQUEST
    single_pass = provider in token_setting or (provider == "groq" and images_per_request == 1)
    # Never auto-switch Gemini to a different/paid model unless explicitly opted in.
    escalation_model = (
        os.getenv("GEMINI_ESCALATION_MODEL", "").strip()
        if provider == "gemini" and os.getenv("GEMINI_AUTO_ESCALATE", "false").lower() in ("1", "true", "yes")
        else ""
    )
    if escalation_model and "pro" in escalation_model.lower():
        escalation_model = ""
    return {
        "provider": provider,
        "api_key": api_key,
        "model": model,
        "base_url": base_url,
        "missing_message": missing_msg,
        "timeout": float(os.getenv("AI_REQUEST_TIMEOUT_SECONDS", "180" if provider == "gemini" else "60")),
        "max_retries": max(0, int(os.getenv("AI_MAX_RETRIES", "2"))),
        "temperature": float(os.getenv("AI_TEMPERATURE", "0.1")),
        "max_completion_tokens": int(os.getenv(
            token_setting.get(provider, "AI_MAX_COMPLETION_TOKENS"),
            "24576" if provider == "gemini" else "8192",
        )),
        "images_per_request": images_per_request,
        "row_rereads": min(3, max(0, int(os.getenv("GRID_ROW_REREADS", "3")))),
        "extraction_mode": os.getenv("EXTRACTION_MODE", "grid").strip().lower(),
        "single_pass": os.getenv("EXTRACTION_MODE", "grid").strip().lower() == "grid" or os.getenv("AI_SINGLE_PASS", str(single_pass)).lower() in ("1", "true", "yes"),
        "escalation_model": escalation_model,
        "dense_row_threshold": max(1, int(os.getenv("GEMINI_DENSE_ROW_THRESHOLD", "10"))),
    }


def has_real_api_key(value: str | None) -> bool:
    if not value:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    return not stripped.lower().startswith(PLACEHOLDER_KEY_PREFIXES)


def is_storage_confirmed_persistent() -> bool:
    """Return True only when server storage is explicitly marked persistent."""
    return os.getenv("MEDIFLOW_TEMPORARY_STORAGE", "").strip().lower() == "false"

