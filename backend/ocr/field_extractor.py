"""OCR-first critical-field extractor keeping raw printed separators & totals intact."""
from __future__ import annotations

import re
from typing import Any

from backend.ocr.base import OcrPageResult

LABEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "invoice_number": re.compile(r"(?:tax\s*invoice|invoice|inv|bill)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "invoice_date": re.compile(r"(?:invoice|inv|bill)\s*date\s*[:\-]?", re.IGNORECASE),
    "supplier_gstin": re.compile(r"gst(?:in|\s*no\.?)?\s*[:\-]?", re.IGNORECASE),
    "order_number": re.compile(r"(?:order|p\.?o\.?)\s*(?:no\.?|number)\s*[:\-]?", re.IGNORECASE),
    "irn": re.compile(r"\birn\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "eway_bill": re.compile(r"e[\-\s]?way\s*bill\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "invoice_total_before_rounding": re.compile(r"(?:net\s*invoice\s*(?:amt|amount)|sub\s*total)\s*[:\-]?", re.IGNORECASE),
    "round_off": re.compile(r"round(?:ing)?\s*off\s*[:\-]?", re.IGNORECASE),
    "net_payable_amount": re.compile(r"(?:net\s*payable|grand\s*total|amount\s*payable)\s*[:\-]?", re.IGNORECASE),
}


def extract_labeled_fields(ocr_result: OcrPageResult) -> dict[str, dict[str, Any]]:
    """Locate candidate critical fields and exact bounding boxes from OCR line text."""
    found: dict[str, dict[str, Any]] = {}
    for line in ocr_result.lines:
        txt = line.text.strip()
        if not txt:
            continue
        for field_name, pat in LABEL_PATTERNS.items():
            if field_name in found:
                continue
            m = pat.search(txt)
            if not m:
                continue
            tail = txt[m.end():].strip()
            token = tail.split()[0] if tail else ""
            if not token:
                continue
            if field_name == "invoice_number" and not any(ch.isdigit() for ch in token):
                continue
            if field_name == "supplier_gstin":
                cand = re.sub(r"[^A-Za-z0-9]", "", token).upper()
                if len(cand) < 15:
                    continue
                token = cand[:15]
            found[field_name] = {
                "value": token,
                "bbox": line.bbox,
                "orig_bbox": line.orig_bbox,
                "confidence": line.confidence,
            }
    return found
