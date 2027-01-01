"""Flexible layout detector separating header, table header, medicine rows, totals, and footer."""
from __future__ import annotations

import re

from backend.ocr.base import LayoutRegion, OcrLine, OcrPageResult

TABLE_HEADER_KEYWORDS = (
    "description", "product", "item", "particular", "material",
    "hsn", "pack", "batch", "exp", "mfg", "mrp", "ptr", "pts",
    "qty", "quantity", "free", "bonus", "disc", "taxable",
    "cgst", "sgst", "igst", "rate", "amount", "net",
)

TOTALS_RE = re.compile(
    r"\b(sub\s*total|grand\s*total|total\s*taxable|net\s*invoice|net\s*payable|round(?:ing)?\s*off|tds\s*to\s*be|total\s*gst|amount\s*in\s*words)\b",
    re.IGNORECASE,
)

FOOTER_RE = re.compile(
    r"\b(terms\s*(?:&|and)\s*conditions|for\s+.*?(?:ltd|limited|pharma|healthcare)|authori[sz]ed\s*signatory|jurisdiction|bank\s*name|ifsc\s*code|declaration|e\.?\s*&\s*o\.?\s*e)\b",
    re.IGNORECASE,
)


def _union_bbox(lines: list[OcrLine]) -> list[int]:
    if not lines:
        return [0, 0, 0, 0]
    return [
        min(ln.bbox[0] for ln in lines),
        min(ln.bbox[1] for ln in lines),
        max(ln.bbox[2] for ln in lines),
        max(ln.bbox[3] for ln in lines),
    ]


def is_table_header_line(text: str) -> bool:
    low = text.lower()
    hits = sum(1 for kw in TABLE_HEADER_KEYWORDS if kw in low)
    return hits >= 3


def detect_layout_regions(ocr_result: OcrPageResult) -> list[LayoutRegion]:
    """Segment OCR lines into semantic invoice regions without assuming a fixed supplier layout."""
    sorted_lines = sorted(ocr_result.lines, key=lambda ln: (ln.bbox[1], ln.bbox[0]))
    header_lines: list[OcrLine] = []
    table_header_lines: list[OcrLine] = []
    body_lines: list[OcrLine] = []
    totals_lines: list[OcrLine] = []
    footer_lines: list[OcrLine] = []

    mode = "header"
    for ln in sorted_lines:
        txt = ln.text.strip()
        if not txt:
            continue
        if is_table_header_line(txt) and mode in ("header", "table_header"):
            table_header_lines.append(ln)
            mode = "medicine_body"
            continue
        if mode == "medicine_body" and FOOTER_RE.search(txt):
            footer_lines.append(ln)
            mode = "footer"
            continue
        if mode in ("medicine_body", "totals") and TOTALS_RE.search(txt):
            totals_lines.append(ln)
            mode = "totals"
            continue
        if mode == "header":
            header_lines.append(ln)
        elif mode == "medicine_body":
            body_lines.append(ln)
        elif mode == "totals":
            totals_lines.append(ln)
        else:
            footer_lines.append(ln)

    regions: list[LayoutRegion] = []
    for rtype, rlines in (
        ("header", header_lines),
        ("table_header", table_header_lines),
        ("medicine_body", body_lines),
        ("totals", totals_lines),
        ("footer", footer_lines),
    ):
        if rlines:
            regions.append(LayoutRegion(region_type=rtype, bbox=_union_bbox(rlines), lines=rlines))
    return regions
