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
    "supplier_gstin": re.compile(r"\bgst(?:in(?:\s*no\.?|\s*/\s*unique\s+id)?|\s*no\.?)?\s*[:\-]?", re.IGNORECASE),
    "order_number": re.compile(r"\b(?:order|p\.?\s*o\.?)\s*(?:no\.?|number|ref(?:erence)?\.?)(?!\s*date)\s*[:\-]?", re.IGNORECASE),
    "cheque_number": re.compile(r"\bcheq(?:ue)?\s*(?:no\.?|number)\s*[:\-]?", re.IGNORECASE),
    "buyer_code": re.compile(r"(?:customer|cust\.?|party|dealer|buyer)\s*code\s*[:\-]?", re.IGNORECASE),
    "irn": re.compile(r"\b(?:irn|i\.?r\.?)\s*(?:no\.?|number)?\s*[:\-]?", re.IGNORECASE),
    "eway_bill": re.compile(r"e[\-\s]?way\s*bill\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "invoice_total_before_rounding": re.compile(r"(?:net\s*invoice\s*(?:amt|amount)|sub\s*total)\s*[:\-]?", re.IGNORECASE),
    "round_off": re.compile(r"round(?:ing)?\s*off\s*[:\-]?", re.IGNORECASE),
    "net_payable_amount": re.compile(r"(?:net\s*payable|grand\s*total|amount\s*payable)\s*[:\-]?", re.IGNORECASE),
}


def extract_labeled_fields(ocr_result: OcrPageResult) -> dict[str, dict[str, Any]]:
    """Locate candidate critical fields and exact bounding boxes from OCR line text."""
    from backend.critical_fields import validate_gstin_checksum

    found: dict[str, dict[str, Any]] = {}
    date = r"\d{1,2}[./-]\d{1,2}[./-]\d{4}"
    # A PAN on the same sheet can distinguish the seller from a second
    # invoice poking out above the page. Use it for ranking only.
    def paired_pan(value, box):
        height = max(box[3] - box[1], 1)
        return any(
            0 < box[1] - line.bbox[1] < height * 2.5
            and abs(box[0] - line.bbox[0]) < height * 1.5
            and re.fullmatch(r"(?:PAN\s*)?[:\-]?\s*" + value[2:12], line.text.strip(), re.I)
            for line in lines
        )

    lines = sorted(ocr_result.lines, key=lambda line: (line.bbox[1], line.bbox[0]))
    for i, line in enumerate(lines):
        txt = line.text.strip()
        # Split only a full date on the explicitly combined document label.
        # A Party Doc. number is the buyer reference, never the invoice ID.
        doc = re.match(r"^doc\.?\s*no\.?\s*/\s*date\b\s*:?\s*(.*)$", txt, re.I)
        if doc:
            other = line
            tail = doc[1]
            if not tail:
                candidates = [v for v in lines if line.bbox[2] <= v.bbox[0] <= line.bbox[2] + 100
                              and abs(v.bbox[1] - line.bbox[1]) < (line.bbox[3] - line.bbox[1]) * .6]
                if len(candidates) == 1:
                    other = candidates[0]
                    tail = other.text.strip().lstrip(": ").strip()
            pair = re.fullmatch(rf"(\S+)\s*/\s*({date})", tail)
            if pair:
                for key, value in zip(("invoice_number", "invoice_date"), pair.groups()):
                    found.setdefault(key, dict(value=value, bbox=other.bbox, orig_bbox=other.orig_bbox,
                                               confidence=min(line.confidence, other.confidence), label="doc_no_date"))
        for key, pat in LABEL_PATTERNS.items():
            for m in pat.finditer(txt):
                field_name = key
                prefix = txt[:m.start()]
                if key == "invoice_number" and re.search(r"(?:e[ -]?way|sap)\s*$", prefix, re.I):
                    continue
                if key == "invoice_date" and re.search(r"(?:due|lr|l\.r\.?|challan|po|order|e[\-\s]?way)\s*$", prefix, re.I):
                    continue
                if key == "invoice_date" and re.search(r"(?:/|ref\.?|supply)\s*$", prefix, re.I):
                    continue
                if key == "order_number" and re.match(r"\.?\s*date\b", txt[m.end():], re.I):
                    continue
                if key == "supplier_gstin":
                    # Ignore "GST ADDRESS:" lines — only match GSTIN / GST NO.
                    if re.search(r"address", txt[m.end():m.end() + 12], re.I):
                        continue
                    if re.search(
                        r"\b(buyer|customer|cust\.?|recipient|consignee|bill(?:ed)?\s*to|ship\s*to)(?:'s)?\s*[:\-]?\s*$",
                        prefix, re.I,
                    ):
                        field_name = "buyer_gstin"
                if field_name in found and key != "supplier_gstin":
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
                    if any(pattern.match(tail) for pattern in LABEL_PATTERNS.values()):
                        continue
                tail = tail.lstrip(":-– ").strip()
                if not tail:
                    continue
                token = tail.split()[0].lstrip(":-– ").rstrip(",;")
                if field_name in ("invoice_number", "order_number", "cheque_number") and not any(ch.isdigit() for ch in token):
                    continue
                if field_name in ("invoice_date", "due_date") and not re.fullmatch(r"\d{1,4}[/.\-]\d{1,2}[/.\-]\d{2,4}", token):
                    continue
                if field_name.endswith("gstin"):
                    if not re.fullmatch(r"[A-Za-z0-9]{15}", token):
                        continue
                    seller = found.get("supplier_gstin", {}).get("value")
                    if token == seller:
                        continue
                    if seller and field_name == "supplier_gstin":
                        if not (paired_pan(token, source.bbox) and validate_gstin_checksum(token)[0]
                                and not paired_pan(seller, found["supplier_gstin"]["bbox"])):
                            field_name = "buyer_gstin"
                    prior = found.get(field_name)
                    if field_name == "buyer_gstin" and prior and (
                        validate_gstin_checksum(prior["value"])[0] or not validate_gstin_checksum(token)[0]
                    ):
                        continue
                found[field_name] = {
                    "value": token, "bbox": source.bbox, "orig_bbox": source.orig_bbox,
                    "confidence": min(line.confidence, source.confidence), "label": m.group().strip().lower(),
                }
    return found



def reconcile_page_header(header, fields: dict[str, dict[str, Any]]) -> bool:
    """Repair only label mix-ups supported by the same printed document."""
    from backend.critical_fields import parse_date_preserve_raw

    def value(key):
        entry = fields.get(key, {})
        return entry.get("value") if entry.get("confidence", 0) >= .85 else None

    number, issued, due = value("invoice_number"), value("invoice_date"), value("due_date")
    if not number or not issued or not parse_date_preserve_raw(issued)["normalized"]:
        return False
    if (fields["invoice_number"]["label"] == "doc_no_date"
            and header.invoice_number == f"{number}/{issued}" and header.invoice_date == issued):
        header.invoice_number = number
        return True
    if (number == header.invoice_number and due and due == header.invoice_date == header.due_date
            and issued != due and fields["invoice_date"]["label"].startswith(("invoice", "inv "))
            and value("supplier_gstin") and value("supplier_gstin") == header.supplier_gstin):
        header.invoice_date = issued
        return True
    return False
