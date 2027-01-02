"""Flexible layout detector separating header, table header, medicine rows, totals, and footer.

Supports BOTH single-line and multi-line wrapped table headers (common on Indian pharma bills
like Mankind, Akumentis, and Zuventus) as well as repeated table headers on continuation pages.
"""
from __future__ import annotations

import re

from backend.ocr.base import LayoutRegion, OcrLine, OcrPageResult

TABLE_HEADER_KEYWORDS = (
    "description", "product", "item", "particular", "material",
    "hsn", "pack", "batch", "exp", "mfg", "mrp", "ptr", "pts",
    "qty", "quantity", "free", "bonus", "disc", "taxable",
    "cgst", "sgst", "igst", "rate", "amount", "amo", "net",
    "date", "cess", "use", "before",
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


def _keyword_hits(text: str) -> set[str]:
    low = text.lower()
    return {kw for kw in TABLE_HEADER_KEYWORDS if kw in low}


def is_table_header_line(text: str) -> bool:
    return len(_keyword_hits(text)) >= 3


def _find_table_header_span(lines: list[OcrLine]) -> tuple[int, int] | None:
    """
    Find the first single-line OR multi-line wrapped table header span (start_idx, end_idx inclusive).
    Uses a sliding window of up to 4 consecutive lines within <= 85px vertical gap.
    """
    n = len(lines)
    for i in range(n):
        if re.search(r"@|\b(?:email|e-?mail|e\.?\s*way\s*bill|vehicle\s*no|p\.?\s*slip)\b", lines[i].text, re.I):
            continue
        single_hits = _keyword_hits(lines[i].text)
        # Skip obvious shipping/address lines that happen to mention 'material'/'date'
        if len(single_hits) >= 3 and ("description" in single_hits or "batch" in single_hits or "hsn" in single_hits or "mrp" in single_hits or "qty" in single_hits):
            end = i
            while end + 1 < n and (lines[end + 1].bbox[1] - lines[end].bbox[1]) <= 30:
                nxt_hits = _keyword_hits(lines[end + 1].text)
                if nxt_hits and len(nxt_hits & {"batch", "exp", "mfg", "date", "disc", "cgst", "sgst", "igst", "net", "amount", "amo", "qty", "mrp", "ptr", "pts", "cess", "use", "before"}) >= 1:
                    end += 1
                else:
                    break
            return i, end

        # Multi-line wrapped header window (e.g. Mankind: line 1 = Material Description, line 2 = Mfg Name, line 3 = Batch / Amount, line 4 = Exp Date / Net Amo)
        window_hits = set(single_hits)
        last_y = lines[i].bbox[1]
        for j in range(i + 1, min(n, i + 4)):
            if (lines[j].bbox[1] - last_y) > 45:
                break
            last_y = lines[j].bbox[1]
            window_hits.update(_keyword_hits(lines[j].text))
            has_core = bool(window_hits & {"description", "material", "batch", "hsn", "mrp", "qty", "ptr", "pts"})
            if has_core and len(window_hits) >= 4:
                end = j
                while end + 1 < n and (lines[end + 1].bbox[1] - lines[end].bbox[1]) <= 26:
                    nxt_hits = _keyword_hits(lines[end + 1].text)
                    if nxt_hits & {"batch", "exp", "mfg", "cgst", "sgst", "igst", "net", "amo", "amount", "disc"}:
                        end += 1
                    else:
                        break
                return i, end
    return None


def _align_cells(lines: list[OcrLine]) -> list[OcrLine]:
    """Group separate Paddle detections on one baseline for table parsing only."""
    groups: list[list[OcrLine]] = []
    for line in lines:
        if groups:
            first = groups[-1][0].bbox
            box = line.bbox
            overlap = min(first[3], box[3]) - max(first[1], box[1])
            if overlap >= .6 * max(first[3] - first[1], box[3] - box[1]):
                groups[-1].append(line)
                continue
        groups.append([line])
    rows = []
    for cells in groups:
        if len(cells) == 1:
            rows.append(cells[0])
            continue
        cells.sort(key=lambda cell: cell.bbox[0])
        original = [min(c.orig_bbox[0] for c in cells), min(c.orig_bbox[1] for c in cells),
                    max(c.orig_bbox[2] for c in cells), max(c.orig_bbox[3] for c in cells)]
        rows.append(OcrLine(" ".join(c.text for c in cells), _union_bbox(cells), original,
                            min(c.confidence for c in cells), [w for c in cells for w in c.words]))
    return rows


def detect_layout_regions(ocr_result: OcrPageResult) -> list[LayoutRegion]:
    """Segment OCR lines into semantic invoice regions without assuming a fixed supplier layout."""
    sorted_lines = sorted(ocr_result.lines, key=lambda ln: (ln.bbox[1], ln.bbox[0]))
    if not sorted_lines:
        return []

    if ocr_result.engine == "paddleocr-js":
        sorted_lines = _align_cells(sorted_lines)
    span = _find_table_header_span(sorted_lines)
    if span is None:
        # Surface numbered continuation rows without assuming column positions.
        starts = [i for i, ln in enumerate(sorted_lines)
                  if re.match(r"^\s*\d{1,3}\.?\s+\S+", ln.text)
                  and ln.bbox[0] <= max(120, ocr_result.width * .18)]
        if not starts:
            return [LayoutRegion(region_type="header", bbox=_union_bbox(sorted_lines), lines=sorted_lines)]
        span = (starts[0], starts[0] - 1)

    h_start, h_end = span
    header_lines = sorted_lines[:h_start]
    table_header_lines = sorted_lines[h_start : h_end + 1]
    body_lines: list[OcrLine] = []
    totals_lines: list[OcrLine] = []
    footer_lines: list[OcrLine] = []

    mode = "medicine_body"
    for ln in sorted_lines[h_end + 1 :]:
        txt = ln.text.strip()
        if not txt:
            continue
        if mode == "medicine_body" and is_table_header_line(txt):
            # Repeated table header on continuation pages — keep in table_header, not as fake medicine row.
            table_header_lines.append(ln)
            continue
        if mode == "medicine_body" and FOOTER_RE.search(txt):
            footer_lines.append(ln)
            mode = "footer"
            continue
        if mode in ("medicine_body", "totals") and TOTALS_RE.search(txt):
            totals_lines.append(ln)
            mode = "totals"
            continue
        if mode == "medicine_body":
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
