"""OCR-first critical-field extractor keeping raw printed separators & totals intact."""
from __future__ import annotations

import re
from typing import Any

from backend.ocr.base import OcrPageResult

LABEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "invoice_number": re.compile(r"(?:tax\s*invoice|invoice|inv|bill)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "sap_invoice_number": re.compile(r"\bsap\s*(?:invoice|inv)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "invoice_date": re.compile(r"(?:invoice|inv|bill)\s*date\s*[:\-]?", re.IGNORECASE),
    "supplier_gstin": re.compile(r"\bgst(?:in|\s*no\.?)?\s*[:\-]?", re.IGNORECASE),
    "order_number": re.compile(r"(?:order|p\.?o\.?)\s*(?:no\.?|number)\s*[:\-]?", re.IGNORECASE),
    "buyer_code": re.compile(r"(?:customer|cust\.?|party|dealer|buyer)\s*code\s*[:\-]?", re.IGNORECASE),
    "irn": re.compile(r"\birn\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "eway_bill": re.compile(r"e[\-\s]?way\s*bill\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "invoice_total_before_rounding": re.compile(r"(?:net\s*invoice\s*(?:amt|amount)|sub\s*total)\s*[:\-]?", re.IGNORECASE),
    "round_off": re.compile(r"round(?:ing)?\s*off\s*[:\-]?", re.IGNORECASE),
    "net_payable_amount": re.compile(r"(?:net\s*payable|grand\s*total|amount\s*payable)\s*[:\-]?", re.IGNORECASE),
}


def extract_labeled_fields(ocr_result: OcrPageResult) -> dict[str, dict[str, Any]]:
    """Locate candidate critical fields and exact bounding boxes from OCR line text."""
    found: dict[str, dict[str, Any]] = {}
    lines = sorted(ocr_result.lines, key=lambda line: (line.bbox[1], line.bbox[0]))
    for i, line in enumerate(lines):
        txt = line.text.strip()
        for key, pat in LABEL_PATTERNS.items():
            for m in pat.finditer(txt):
                field_name = key
                if key == "invoice_number" and re.search(r"(?:e[ -]?way|sap)\s*$", txt[:m.start()], re.I):
                    continue
                if key == "supplier_gstin" and re.search(
                    r"\b(buyer|customer|recipient|consignee|bill(?:ed)?\s*to|ship\s*to)(?:'s)?\s*[:\-]?\s*$", txt[:m.start()], re.I
                ):
                    field_name = "buyer_gstin"
                if field_name in found:
                    continue
                tail = txt[m.end():].strip()
                source = line
                if not tail:
                    x, y, right, bottom = line.bbox
                    h = max(1, bottom - y)
                    nearby = [other for other in lines[max(0,i-5):i+6] if other is not line and
                              ((abs(other.bbox[1]-y) < h*.6 and right-3 <= other.bbox[0] <= right+10*h)
                               or (bottom-2 <= other.bbox[1] <= bottom+1.5*h and abs(other.bbox[0]-x) <= 3*h))]
                    if len(nearby) != 1:
                        continue
                    source = nearby[0]
                    tail = source.text.strip()
                    if any(pattern.search(tail) for pattern in LABEL_PATTERNS.values()):
                        continue
                if not tail:
                    continue
                token = tail.split()[0]
                if field_name == "invoice_number" and not any(ch.isdigit() for ch in token):
                    continue
                if field_name.endswith("gstin") and not re.fullmatch(r"[A-Za-z0-9]{15}", token):
                    continue
                found[field_name] = {
                    "value": token, "bbox": source.bbox, "orig_bbox": source.orig_bbox,
                    "confidence": min(line.confidence, source.confidence),
                }
    return found

