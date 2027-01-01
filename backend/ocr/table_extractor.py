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
    ("manufacturer_raw", re.compile(r"^(mfg\.?\s*name|mfr|mfgr|manufacturer|company)$", re.IGNORECASE)),
    ("batch_number_raw", re.compile(r"^batch", re.IGNORECASE)),
    ("manufacturing_date_raw", re.compile(r"^(mfg\.?\s*date|mfd)$", re.IGNORECASE)),
    ("expiry_date_raw", re.compile(r"^exp", re.IGNORECASE)),
    ("old_mrp", re.compile(r"^mrp\s*old$", re.IGNORECASE)),
    ("ptr_raw", re.compile(r"^(?:price\s*)?t\.?p\.?$", re.IGNORECASE)),
    ("billing_rate_raw", re.compile(r"^(?:price\s*)?s\.?p\.?$", re.IGNORECASE)),
    ("mrp_raw", re.compile(r"^mrp", re.IGNORECASE)),
    ("ptr_raw", re.compile(r"^p\.?t\.?r", re.IGNORECASE)),
    ("pts_raw", re.compile(r"^p\.?t\.?s", re.IGNORECASE)),
    ("purchase_rate_raw", re.compile(r"^(p\.?\s*rate|pur\.?\s*rate|rate)$", re.IGNORECASE)),
    ("billing_rate_raw", re.compile(r"^bill.*rate", re.IGNORECASE)),
    ("bonus_quantity_raw", re.compile(r"^(free|bonus|sch\.?\s*qty)$", re.IGNORECASE)),
    ("invoice_quantity_raw", re.compile(r"^(qty|quantity|sale\s*qty|billed\s*qty)$", re.IGNORECASE)),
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
EXP_DATE_RE = re.compile(r"\b(?:0[1-9]|1[0-2])[./\-](?:2\d|3\d|202\d|203\d)\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[\-/]?(?:2\d|3\d|202\d|203\d)\b", re.IGNORECASE)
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
        for index, w in enumerate(ln.words):
            following = ln.words[index + 1].text if index + 1 < len(ln.words) else ""
            key = _match_column_key(w.text)
            if w.text.lower() == "mrp" and following.lower() == "old":
                key = "old_mrp"
            if w.text.lower() == "disc" and following == "%":
                key = "discount_percent_raw"
            if key:
                center_x = (w.bbox[0] + w.bbox[2]) // 2
                anchors.append((center_x, key))
    if len(anchors) < 2:
        return []
    anchors.sort(key=lambda pair: pair[0])
    # VALUE and NET VALUE are distinct on discounted bills.
    if sum(key == "net_amount_raw" for _, key in anchors) > 1:
        net_x = max(x for x, key in anchors if key == "net_amount_raw")
        anchors = [(x, "gross_value" if key == "net_amount_raw" and net_x - x >= 100 else key)
                   for x, key in anchors]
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
                if not key or key in ("row_number", "old_mrp", "gross_value"):
                    continue
                if key == "item_name_raw" and SERIAL_START_RE.match(w.text.strip()):
                    continue
                buckets.setdefault(key, []).append(w.text)
        for key, tokens in buckets.items():
            joined = " ".join(tokens).strip()
            if joined:
                if key == "expiry_date_raw" and len(tokens) > 1 and EXP_DATE_RE.fullmatch(tokens[0]):
                    joined = tokens[0]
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


def _cell_rows(result: OcrPageResult, photo_id: str | None) -> list[StructuredMedicineRow]:
    """Use batch + expiry as row anchors when Paddle returns individual cells without serials."""
    lines = result.lines

    def cx(cell):
        return (cell.bbox[0] + cell.bbox[2]) / 2

    def cy(cell):
        return (cell.bbox[1] + cell.bbox[3]) / 2

    exp = next((l for l in lines if re.fullmatch(r"expiry(?: date)?", l.text.strip(), re.I)), None)
    if not exp:
        return []
    h = max(1, exp.bbox[3] - exp.bbox[1])
    headers = [l for l in lines if abs(cy(l) - cy(exp)) < 1.6 * h]
    batch = next((l for l in headers if re.fullmatch(r"batch(?: no\.?| number)?", l.text.strip(), re.I)), None)
    if not batch or cx(batch) >= cx(exp) or any(_match_column_key(l.text) == "row_number" for l in headers):
        return []
    dates = sorted((l for l in lines if l.bbox[1] >= exp.bbox[3] and abs(cx(l) - cx(exp)) < 1.5 * h
                    and EXP_DATE_RE.fullmatch(l.text.strip())), key=cy)
    if len(dates) < 2:
        return []
    desc_hdr = next((l for l in headers if re.search(r"desc|product|particular|item\s*name|medicine", l.text, re.I)), None)
    name_offset = (cy(desc_hdr) - cy(exp)) if desc_hdr else 0.0
    code_name_re = re.compile(r"^(?:([A-Z]{2,4}\d{5,8})\s+)?(?:(\d{6,8})\s+)?([A-Za-z]{3}.*)$")
    rows = []
    for date in dates:
        nearby = [l for l in lines if abs(cy(l) - cy(date)) < .9 * h and cx(l) < cx(date)]
        batches = [l for l in nearby if abs(l.bbox[2] - batch.bbox[2]) < 1.5 * h
                   and re.fullmatch(r"(?=.*\d)[\w/-]{4,}", l.text.strip().split()[-1] if l.text.strip() else "")]
        names = [
            l for l in lines
            if cx(l) < cx(date)
            and abs(cy(l) - (cy(date) + name_offset)) < .75 * h
            and l.bbox[0] < batch.bbox[0] - 3 * h
            and (not desc_hdr or (l.bbox[0] < desc_hdr.bbox[2] and l.bbox[2] > desc_hdr.bbox[0]))
            and code_name_re.match(l.text.strip())
        ]
        if len(batches) != 1 or not names:
            return []
        code = batches[0]
        # Pick the description closest vertically to the skewed row line, never by leftmost x.
        name = min(names, key=lambda l: abs(cy(l) - (cy(date) + name_offset)))
        m_cn = code_name_re.match(name.text.strip())
        rows.append(StructuredMedicineRow(
            source_page=result.page_number, source_photo_id=photo_id, row_number=len(rows) + 1,
            item_code_raw=m_cn.group(1) if m_cn else None,
            hsn_code_raw=m_cn.group(2) if m_cn else None,
            item_name_raw=m_cn.group(3).strip() if m_cn else name.text.strip(),
            batch_number_raw=code.text.split()[-1],
            expiry_date_raw=date.text.strip(), name_fragment=True,
            bbox=[name.bbox[0], min(name.bbox[1], date.bbox[1]), date.bbox[2], max(name.bbox[3], date.bbox[3])],
            ocr_confidence=min(name.confidence, code.confidence, date.confidence),
        ))
    # Skew moves distant columns vertically. Require a complete ordered column
    # and check every offset before using even one cell as independent evidence.
    columns = [
        (re.compile(r"^(?:PTR|(?:PRICE\s*)?T\.?P\.?)$", re.I), "ptr_raw"),
        (re.compile(r"^(?:QTY|SALE\s*QTY)$", re.I), "invoice_quantity_raw"),
        (re.compile(r"^RATE/PTS$", re.I), "pts_raw"),
    ]
    if any(re.fullmatch(r"TP\s*/\s*PTR Value", l.text, re.I) for l in headers):
        columns.append((re.compile(r"^TRADE$", re.I), "billing_rate_raw"))
    for pat, attr in columns:
        header = next((l for l in headers if pat.fullmatch(l.text.strip())), None)
        if not header:
            continue
        cells = sorted((l for l in lines if l.bbox[1] >= header.bbox[3]
                        and abs(cx(l) - cx(header)) < 1.35 * h and l.confidence >= .85
                        and PRICE_RE.fullmatch(l.text.strip())), key=cy)
        offset = cy(header) - cy(exp)
        if len(cells) == len(rows) and all(abs(cy(c) - cy(d) - offset) < h for c, d in zip(cells, dates)):
            for row, cell in zip(rows, cells):
                setattr(row, attr, cell.text.strip())
    return rows


def extract_table_rows_from_ocr(
    ocr_result: OcrPageResult,
    *,
    photo_id: str | None = None,
) -> list[StructuredMedicineRow]:
    """
    Reconstruct structured medicine rows from OCR result (ruled OR unruled tables).
    Groups multi-line product continuations into a single StructuredMedicineRow.
    """
    if ocr_result.engine == "paddleocr-js":
        anchored = _cell_rows(ocr_result, photo_id)
        if anchored:
            return anchored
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



def reconcile_trade_prices(items, result: OcrPageResult) -> bool:
    """Distinguish printed unit trade prices from extended TP/PTR values and fill missing PTR from exact OCR cells."""
    from backend.validation import to_decimal

    if not items:
        return False
    labels = {re.sub(r"\s+", "", line.text.upper()) for line in result.lines}
    extended = {"TRADE", "TP/PTRVALUE", "PTS"}.issubset(labels)
    has_tp = any(re.fullmatch(r"PTR|(?:PRICE)?T\.?P\.?", lab) for lab in labels)
    if not extended and "RATE/PTS" not in labels and not has_tp:
        return False
    rows = _cell_rows(result, None)
    if not rows or len(rows) != len(items):
        return False
    changed = False
    for row, item in zip(rows, items):
        rate, ptr = to_decimal(item.billing_rate), to_decimal(item.ptr)
        same_batch = item.batch_number and row.batch_number_raw == item.batch_number
        ocr_ptr = to_decimal(row.ptr_raw)
        if ptr is None and same_batch and ocr_ptr is not None and (rate is None or ocr_ptr >= rate):
            item.ptr = row.ptr_raw
            ptr = ocr_ptr
            changed = True
        if (row.pts_raw and not item.pts and rate and rate == to_decimal(row.pts_raw)
                and (same_batch or (row.item_name_raw == item.item_name and row.invoice_quantity_raw
                                    and row.invoice_quantity_raw == item.invoice_quantity))):
            item.pts = row.pts_raw
            changed = True
        if not extended or not same_batch:
            continue
        qty = to_decimal(item.paid_quantity or item.invoice_quantity)
        if not rate or rate <= 0 or rate != to_decimal(row.billing_rate_raw) or not qty or qty <= 1:
            continue
        if ptr == rate * qty:
            item.ptr = row.billing_rate_raw
            changed = True
    return changed
