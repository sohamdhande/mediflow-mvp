"""OCR-first critical-field extractor keeping raw printed separators & totals intact."""
from __future__ import annotations

import re
from typing import Any

from backend.ocr.base import OcrPageResult

LABEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "invoice_number": re.compile(r"(?:tax\s*invoice|invoice|inv|bill)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "sap_invoice_number": re.compile(r"\bsap\s*(?:invoice|inv)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "invoice_date": re.compile(r"(?:invoice|inv|bill)\s*date\s*[:\-]?|\bdate\s*[:\-]", re.IGNORECASE),
    "due_date": re.compile(r"(?:payment\s*)?due\s*date\s*[:\-]?", re.IGNORECASE),
    "supplier_gstin": re.compile(r"\bgst(?:in|\s*no\.?)?\s*[:\-]?", re.IGNORECASE),
    "order_number": re.compile(r"(?:order|p\.?o\.?)\s*(?:no\.?|number)\s*[:\-]?", re.IGNORECASE),
    "buyer_code": re.compile(r"(?:customer|cust\.?|party|dealer|buyer)\s*code\s*[:\-]?", re.IGNORECASE),
    "irn": re.compile(r"\b(?:irn|i\.?r\.?)\s*(?:no\.?|number)?\s*[:\-]?", re.IGNORECASE),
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
                prefix = txt[:m.start()]
                if key == "invoice_number" and re.search(r"(?:e[ -]?way|sap)\s*$", prefix, re.I):
                    continue
                if key == "invoice_date" and re.search(r"(?:due|lr|l\.r\.?|challan|po|order|e[\-\s]?way)\s*$", prefix, re.I):
                    continue
                if key == "supplier_gstin":
                    # Ignore "GST ADDRESS:" lines — only match GSTIN / GST NO.
                    if re.search(r"address", txt[m.end():m.end() + 12], re.I):
                        continue
                    if re.search(
                        r"\b(buyer|customer|recipient|consignee|bill(?:ed)?\s*to|ship\s*to)(?:'s)?\s*[:\-]?\s*$",
                        prefix, re.I,
                    ):
                        field_name = "buyer_gstin"
                if field_name in found:
                    # A second distinct GSTIN line belongs to the buyer section when buyer_gstin is empty.
                    if field_name == "supplier_gstin" and "buyer_gstin" not in found:
                        field_name = "buyer_gstin"
                    else:
                        continue
                tail = txt[m.end():].strip()
                source = line
                if not tail:
                    x, y, right, bottom = line.bbox
                    w = max(1, right - x)
                    h = max(1, bottom - y)
                    is_vertical = h > w * 1.4
                    if is_vertical:
                        # Sideways 90° text: value sits either immediately below along the same x-column,
                        # OR on the immediately adjacent line (for wrapped values like IR NO. + hex hash).
                        nearby = [
                            other for other in lines
                            if other is not line
                            and (
                                (abs(other.bbox[0] - x) < max(w * 0.9, 12)
                                 and bottom - 3 <= other.bbox[1] <= bottom + 10 * w)
                                or (key == "irn"
                                    and abs(other.bbox[1] - y) <= max(w * 1.5, 24)
                                    and 0 <= x - other.bbox[2] + w <= max(w * 2.5, 40)
                                    and re.match(r"^[0-9a-fA-F]{16,}$", other.text.strip()))
                            )
                        ]
                    else:
                        nearby = [
                            other for other in lines
                            if other is not line and (
                                (abs(other.bbox[1] - y) < max(h * 0.9, 12) and right - 3 <= other.bbox[0] <= right + 10 * h)
                                or (bottom - 2 <= other.bbox[1] <= bottom + 1.5 * h and abs(other.bbox[0] - x) <= 3 * h)
                            )
                        ]
                    if not nearby:
                        continue
                    source = min(
                        nearby,
                        key=lambda o: (o.bbox[1] - bottom) if is_vertical else abs(o.bbox[0] - right) + abs(o.bbox[1] - y),
                    )
                    tail = source.text.strip()
                    if any(pattern.search(tail) for pattern in LABEL_PATTERNS.values()):
                        continue
                tail = tail.lstrip(":-– ").strip()
                if not tail:
                    continue
                token = tail.split()[0].lstrip(":-– ").rstrip(",;")
                if field_name == "invoice_number" and not any(ch.isdigit() for ch in token):
                    continue
                if field_name == "invoice_date" and not re.search(r"\d{1,4}[/.\-]\d{1,2}[/.\-]\d{2,4}", token):
                    continue
                if field_name.endswith("gstin"):
                    if not re.fullmatch(r"[A-Za-z0-9]{15}", token):
                        continue
                    if field_name == "buyer_gstin" and found.get("supplier_gstin", {}).get("value") == token:
                        continue
                found[field_name] = {
                    "value": token, "bbox": source.bbox, "orig_bbox": source.orig_bbox,
                    "confidence": min(line.confidence, source.confidence),
                }
    return found

