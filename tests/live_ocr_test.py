"""Manual live local OCR test script (uses Tesseract on real invoice photos).

Usage:
    python tests/live_ocr_test.py path/to/invoice_page.jpg
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.critical_fields import find_labeled_field_bboxes
from backend.ocr_engine import get_ocr_engine


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python tests/live_ocr_test.py <image_path>")
    img_path = Path(sys.argv[1])
    if not img_path.is_file():
        raise SystemExit(f"File not found: {img_path}")
    engine = get_ocr_engine()
    if not engine.available():
        raise SystemExit("OCR engine is not available on this machine.")
    result = engine.recognize_image(img_path, page_number=1)
    labeled = find_labeled_field_bboxes(result)
    print(json.dumps({
        "engine": engine.name,
        "lines_detected": len(result.lines),
        "labeled_fields": labeled,
        "warnings": result.warnings,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

