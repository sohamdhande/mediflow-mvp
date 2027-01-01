"""Supplier-agnostic OCR-first table reconstruction for ruled and unruled pharma invoices.

Replaces rigid 19-column assumptions with dynamic column-band detection driven by table
header keywords, plus multi-line product block clustering (so Line 1: name/pack,
Line 2: manufacturer/batch, Line 3: HSN/expiry merge into ONE StructuredMedicineRow).
"""
from __future__ import annotations

import re

from backend.ocr.base import OcrLine, OcrPageResult, OcrWord, StructuredMedicineRow
from backend.ocr.layout_detector import detect_layout_regions

# Canonical column key -> header regex patterns
COLUMN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("row_number", re.compile(r"^(sr\.?\s*no\.?|s\.?\s*no\.?|#|sl\.?)$", re.IGNORECASE)),
    ("item_code_raw", re.compile(r"^(code|mat\.?\s*code|item\s*code|material)$", re.IGNORECASE)),
    ("item_name_raw", re.compile(r"(desc|description|product|particular|item\s*name|medicine)", re.IGNORECASE)),
    ("hsn_code_raw", re.compile(r"^hsn", re.IGNORECASE)),
    ("packing_raw", re.compile(r"^pack", re.IGNORECASE)),
    ("manufacturer_raw", re.compile(r"^(mfg\.?\s*name|mfr|manufacturer|company)$", re.IGNORECASE)),
    ("batch_number_raw", re.compile(r"^batch", re.IGNORECASE)),
    ("manufacturing_date_raw", re.compile(r"^(mfg\.?\s*date|mfd)$", re.IGNORECASE)),
    ("expiry_date_raw", re.compile(r"^exp", re.IGNORECASE)),
    ("mrp_raw", re.compile(r"^mrp", re.IGNORECASE)),
    ("ptr_raw", re.compile(r"^p\.?t\.?r", re.IGNORECASE)),
    ("pts_raw", re.compile(r"^p\.?t\.?s", re.IGNORECASE)),
    ("purchase_rate_raw", re.compile(r"^(p\.?\s*rate|pur\.?\s*rate|rate)$", re.IGNORECASE)),
    ("billing_rate_raw", re.compile(r"^bill.*rate", re.IGNORECASE)),
    ("bonus_quantity_raw", re.compile(r"^(free|bonus|sch\.?\s*qty)$", re.IGNORECASE)),
    ("invoice_quantity_raw", re.compile(r"^(qty|quantity|billed\s*qty)$", re.IGNORECASE)),
    ("discount_percent_raw", re.compile(r"^disc\.?\s*%$", re.IGNORECASE)),
    ("discount_amount_raw", re.compile(r"^disc", re.IGNORECASE)),
    ("taxable_value_raw", re.compile(r"^taxable", re.IGNORECASE)),
    ("cgst_rate_raw", re.compile(r"^cgst\s*%", re.IGNORECASE)),
    ("cgst_amount_raw", re.compile(r"^cgst", re.IGNORECASE)),
    ("sgst_rate_raw", re.compile(r"^sgst\s*%", re.IGNORECASE)),
    ("sgst_amount_raw", re.compile(r"^sgst", re.IGNORECASE)),
    ("igst_rate_raw", re.compile(r"^igst\s*%", re.IGNORECASE)),
    ("igst_amount_raw", re.compile(r"^igst", re.IGNORECASE)),
    ("net_amount_raw", re.compile(r"^(net|amount|total|value)", re.IGNORECASE)),
]

SERIAL_START_RE = re.compile(r"^(\d{1,3})\.?$")
HSN_RE = re.compile(r"\b300[0-9]{1,5}\b")
EXP_DATE_RE = re.compile(r"\b(?:0[1-9]|1[0-2])[/\-](?:2\d|3\d|202\d|203\d)\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[\-/]?(?:2\d|3\d|202\d|203\d)\b", re.IGNORECASE)
PRICE_RE = re.compile(r"^\d{1,6}(?:\.\d{1,2})?$")
NON_ITEM_LINE_RE = re.compile(r"\b(sub\s*total|grand\s*total|page\s*\d+|carried\s*forward|brought\s*forward|hsn\s*summary)\b", re.IGNORECASE)


def _match_column_key(word_text: str) -> str | None:
    cleaned = word_text.strip(" :|")
    if not cleaned:
        return None
    for key, pat in COLUMN_PATTERNS:
        if pat.search(cleaned):
            return key
    return None


def detect_column_bands(header_lines: list[OcrLine]) -> list[tuple[int, int, str]]:
    """Build horizontal column bands (x_start, x_end, field_key) from detected header words."""
    anchors: list[tuple[int, str]] = []
    for ln in header_lines:
        for w in ln.words:
            key = _match_column_key(w.text)
            if key:
                center_x = (w.bbox[0] + w.bbox[2]) // 2
                anchors.append((center_x, key))
    if len(anchors) < 2:
        return []
    anchors.sort(key=lambda pair: pair[0])
    # Deduplicate same column key if closely spaced.
    deduped: list[tuple[int, str]] = []
    for cx, key in anchors:
        if deduped and deduped[-1][1] == key and abs(cx - deduped[-1][0]) < 80:
            continue
        deduped.append((cx, key))
    bands: list[tuple[int, int, str]] = []
    for i, (cx, key) in enumerate(deduped):
        left = 0 if i == 0 else (deduped[i - 1][0] + cx) // 2
        right = 100000 if i == len(deduped) - 1 else (cx + deduped[i + 1][0]) // 2
        bands.append((left, right, key))
    return bands


def _assign_word_to_band(word: OcrWord, bands: list[tuple[int, int, str]]) -> str | None:
    cx = (word.bbox[0] + word.bbox[2]) // 2
    for left, right, key in bands:
        if left <= cx < right:
            return key
    return None


def _is_new_row_start(line: OcrLine, bands: list[tuple[int, int, str]], table_left: int = 0) -> int | None:
    """Detect whether an OCR line starts a new medicine record (explicit serial number at table left)."""
    if not line.words:
        match = re.match(r"^(\d{1,3})\.?\s+\S+", line.text.strip())
        return int(match[1]) if match and line.bbox[0] < max(160, table_left + 120) else None
    first = line.words[0]
    m = SERIAL_START_RE.match(first.text.strip())
    if not m:
        return None
    if bands:
        band_key = _assign_word_to_band(first, bands)
        if band_key in ("row_number", None) or first.bbox[0] < (bands[0][1] + 40):
            return int(m.group(1))
    else:
        limit = max(160, table_left + 120)
        if first.bbox[0] < limit:
            return int(m.group(1))
    return None


def _merge_block_into_row(
    lines: list[OcrLine],
    bands: list[tuple[int, int, str]],
    *,
    page_number: int,
    photo_id: str | None,
    row_number: int | None,
) -> StructuredMedicineRow:
    row = StructuredMedicineRow(
        source_page=page_number,
        source_photo_id=photo_id,
        row_number=row_number,
        bbox=[
            min(ln.bbox[0] for ln in lines),
            min(ln.bbox[1] for ln in lines),
            max(ln.bbox[2] for ln in lines),
            max(ln.bbox[3] for ln in lines),
        ],
        ocr_confidence=round(sum(ln.confidence for ln in lines) / len(lines), 4),
    )

    if bands:
        buckets: dict[str, list[str]] = {}
        for ln in lines:
            for w in ln.words:
                key = _assign_word_to_band(w, bands)
                if not key or key == "row_number":
                    continue
                if key == "item_name_raw" and SERIAL_START_RE.match(w.text.strip()):
                    continue
                buckets.setdefault(key, []).append(w.text)
        for key, tokens in buckets.items():
            joined = " ".join(tokens).strip()
            if joined:
                setattr(row, key, joined)
        # Never invent internal product code from HSN.
        if row.item_code_raw and row.hsn_code_raw and row.item_code_raw == row.hsn_code_raw:
            row.item_code_raw = None
    else:
        # Unruled / headerless fallback: extract unmistakable tokens without guessing ambiguous columns.
        full = " ".join(ln.text for ln in lines)
        hsn_m = HSN_RE.search(full)
        if hsn_m:
            row.hsn_code_raw = hsn_m.group(0)
        exp_m = EXP_DATE_RE.search(full)
        if exp_m:
            row.expiry_date_raw = exp_m.group(0)
        row.item_name_raw = lines[0].text.strip()
        row.warnings.append("Extracted without detected table header bands; verify column alignment.")

    return row


def extract_table_rows_from_ocr(
    ocr_result: OcrPageResult,
    *,
    photo_id: str | None = None,
) -> list[StructuredMedicineRow]:
    """
    Reconstruct structured medicine rows from OCR result (ruled OR unruled tables).
    Groups multi-line product continuations into a single StructuredMedicineRow.
    """
    regions = detect_layout_regions(ocr_result)
    header_region = next((r for r in regions if r.region_type == "table_header"), None)
    body_region = next((r for r in regions if r.region_type == "medicine_body"), None)
    if not body_region or not body_region.lines:
        return []

    bands = detect_column_bands(header_region.lines) if header_region else []
    table_left = header_region.bbox[0] if header_region else body_region.bbox[0]
    blocks: list[tuple[int | None, list[OcrLine]]] = []
    current_serial: int | None = None
    current_block: list[OcrLine] = []

    for ln in body_region.lines:
        txt = ln.text.strip()
        if not txt or NON_ITEM_LINE_RE.search(txt):
            continue
        serial = _is_new_row_start(ln, bands, table_left=table_left)
        if serial is not None:
            if current_block:
                blocks.append((current_serial, current_block))
            current_serial = serial
            current_block = [ln]
        elif current_block:
            # Multi-line continuation of the active product row.
            current_block.append(ln)
        else:
            # Leading line before first serial (keep flagged instead of silently dropping).
            current_serial = None
            current_block = [ln]

    if current_block:
        blocks.append((current_serial, current_block))

    rows: list[StructuredMedicineRow] = []
    for idx, (serial, block) in enumerate(blocks, start=1):
        row = _merge_block_into_row(
            block,
            bands,
            page_number=ocr_result.page_number,
            photo_id=photo_id,
            row_number=serial if serial is not None else idx,
        )
        rows.append(row)
    return rows

