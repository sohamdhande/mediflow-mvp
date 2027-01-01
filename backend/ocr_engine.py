"""Backward-compatible re-export shim for backend.ocr (v0.4+).

Keep this tiny module so legacy imports (`from backend.ocr_engine import ...`)
always stay in sync with the canonical `backend.ocr` package.
"""
from __future__ import annotations

from backend.ocr.base import NullOcrEngine, OcrEngine, OcrLine, OcrPageResult, OcrWord, get_ocr_adapter
from backend.ocr.tesseract_engine import TesseractOcrEngine


def get_ocr_engine() -> OcrEngine:
    return get_ocr_adapter()


__all__ = [
    "NullOcrEngine",
    "OcrEngine",
    "OcrLine",
    "OcrPageResult",
    "OcrWord",
    "TesseractOcrEngine",
    "get_ocr_adapter",
    "get_ocr_engine",
]
