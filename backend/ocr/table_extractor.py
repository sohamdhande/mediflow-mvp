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
    ("manufacturer_raw", re.compile(r"^(mfg\.?\s*(?:name|co\.?)|mfr|mfgr|manufacturer|company)$", re.IGNORECASE)),
    ("batch_number_raw", re.compile(r"^batch", re.IGNORECASE)),
    ("manufacturing_date_raw", re.compile(r"^(mfg\.?\s*(?:date|dt\.?)|mfd)$", re.IGNORECASE)),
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
NON_ITEM_LINE_RE = re.compile(r"\b(sub\s*total|grand\s*total|page\s*\d+|carr(?:y|ied)\s*forward|brought\s*forward|hsn\s*summary)\b", re.IGNORECASE)


def _match_column_key(word_text: str) -> str | None:
    cleaned = word_text.strip(" :|")
    if not cleaned:
        return None
    for key, pat in COLUMN_PATTERNS:
        if pat.search(cleaned):
            return key
    return None


def _effective_words(line: OcrLine) -> list[OcrWord]:
    """Return word bboxes; synthesize proportional token bboxes when an OCR engine emits line boxes only."""
    if line.words:
        return line.words
    tokens = line.text.split()
    if not tokens:
        return []
    x0, y0, x1, y1 = line.bbox
    total_chars = sum(len(t) for t in tokens) + max(0, len(tokens) - 1)
    if total_chars <= 0:
        return []
    span = max(1, x1 - x0)
    words: list[OcrWord] = []
    pos = 0
    for tok in tokens:
        wx0 = x0 + round(span * pos / total_chars)
        pos += len(tok)
        wx1 = x0 + round(span * pos / total_chars)
        pos += 1
        words.append(OcrWord(text=tok, bbox=[wx0, y0, max(wx0 + 1, wx1), y1], orig_bbox=[wx0, y0, max(wx0 + 1, wx1), y1], confidence=line.confidence))
    return words


def detect_column_bands(header_lines: list[OcrLine]) -> list[tuple[int, int, str]]:
    """Build horizontal column bands (x_start, x_end, field_key) from detected header words (including stacked 2-line headers)."""
    all_words: list[OcrWord] = []
    for ln in header_lines:
        all_words.extend(_effective_words(ln))

    def stacked_below(w: OcrWord) -> str:
        cx = (w.bbox[0] + w.bbox[2]) / 2
        h = max(w.bbox[3] - w.bbox[1], 1)
        below = [
            o for o in all_words
            if o is not w and 0 < o.bbox[1] - w.bbox[1] <= h * 2.0
            and abs(((o.bbox[0] + o.bbox[2]) / 2) - cx) <= max(h * 1.4, 24)
        ]
        return min(below, key=lambda o: o.bbox[1] - w.bbox[1]).text.strip() if below else ""

    anchors: list[tuple[int, str]] = []
    for ln in header_lines:
        words = _effective_words(ln)
        for index, w in enumerate(words):
            following = words[index + 1].text if index + 1 < len(words) else ""
            below = stacked_below(w)
            wt = w.text.strip(" :|").lower()
            ft = following.strip(" :|").lower()
            bt = below.strip(" :|").lower()
            key = None
            if wt.startswith("mfg") and (bt.startswith("co") or ft.startswith("co")):
                key = "manufacturer_raw"
            elif wt.startswith("mfg") and (bt.startswith(("dt", "date")) or ft.startswith(("dt", "date"))):
                key = "manufacturing_date_raw"
            elif wt.startswith("exp") and (bt.startswith(("dt", "date")) or ft.startswith(("dt", "date"))):
                key = "expiry_date_raw"
            elif wt == "sale" and (bt == "rate" or ft == "rate"):
                key = "billing_rate_raw"
            elif wt in ("2ty", "qty.", "qty") and any(o.text.strip().lower() == "sale" for o in all_words):
                # A fold through the Qty heading can turn Q into 2.
                key = "invoice_quantity_raw"
            elif wt == "net" and (bt == "rate" or ft == "rate"):
                key = "net_rate"
            elif wt == "taxable" and (bt == "amount" or ft == "amount"):
                key = "taxable_value_raw"
            elif wt == "cgst":
                key = "cgst_rate_raw" if (bt == "%" or ft == "%") else "cgst_amount_raw" if (bt == "amount" or ft == "amount") else None
            elif wt == "sgst":
                key = "sgst_rate_raw" if (bt == "%" or ft == "%") else "sgst_amount_raw" if (bt == "amount" or ft == "amount") else None
            elif wt == "sr" and (bt.startswith("no") or ft.startswith("no")):
                key = "row_number"
            elif wt == "hsn":
                key = "hsn_code_raw"
            elif wt == "product" and ft == "name":
                key = "item_name_raw"
            elif wt == "mrp" and ft == "old":
                key = "old_mrp"
            elif wt == "disc" and (ft == "%" or bt == "%"):
                key = "discount_percent_raw"
            elif wt in ("amount", "co.", "co", "dt.", "dt", "rate", "name", "no.", "no", "%", "(pack)", "code", "of"):
                # Skip second-line sub-headers unless standalone "Amount" (not under Taxable/CGST/SGST).
                if wt == "amount" and not any(
                    o is not w and 0 < w.bbox[1] - o.bbox[1] <= max(w.bbox[3] - w.bbox[1], 1) * 2.0
                    and abs(((o.bbox[0] + o.bbox[2]) / 2) - ((w.bbox[0] + w.bbox[2]) / 2)) <= 32
                    and o.text.strip().lower() in ("taxable", "cgst", "sgst", "igst")
                    for o in all_words
                ):
                    key = "gross_value"
            else:
                key = _match_column_key(w.text)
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
    words = _effective_words(line)
    if not words:
        return None
    first = words[0]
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
            for w in _effective_words(ln):
                key = _assign_word_to_band(w, bands)
                if not key or key in ("row_number", "old_mrp", "gross_value", "net_rate"):
                    continue
                if key == "hsn_code_raw" and not re.fullmatch(r"\d{4,8}", w.text.strip()):
                    # Skip the row serial number or shift a left-aligned product word back into item_name_raw.
                    if SERIAL_START_RE.match(w.text.strip()):
                        continue
                    key = "item_name_raw"
                buckets.setdefault(key, []).append(w.text)
        for key, tokens in buckets.items():
            joined = " ".join(tokens).strip()
            if joined:
                if key in ("expiry_date_raw", "manufacturing_date_raw") and len(tokens) > 1 and EXP_DATE_RE.fullmatch(tokens[0]):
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
    if not batch or cx(batch) >= cx(exp):
        return []
    dates = sorted((l for l in lines if l.bbox[1] >= exp.bbox[3] and abs(cx(l) - cx(exp)) < 1.5 * h
                    and EXP_DATE_RE.fullmatch(l.text.strip())), key=cy)
    if not dates or (len(dates) > 1 and any(_match_column_key(l.text) == "row_number" for l in headers)):
        return []
    desc_hdr = next((l for l in headers if re.search(r"desc|product|particular|item\s*name|medicine", l.text, re.I)), None)
    if len(dates) == 1:
        # One date alone does not establish a complete table. Require a
        # description anchor and only one batch-shaped token in this column.
        from difflib import SequenceMatcher
        if not desc_hdr:
            desc_hdr = next((l for l in headers if SequenceMatcher(None, l.text.lower(), "description").ratio() >= .85), None)
        tokens = [l for l in lines if l.bbox[1] > batch.bbox[3] and abs(cx(l)-cx(batch)) < h
                  and re.fullmatch(r"(?=.*\d)[A-Za-z0-9/-]{4,}", l.text.strip())]
        if not desc_hdr or len(tokens) != 1:
            return []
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
            and not NON_ITEM_LINE_RE.search(l.text)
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

    # On paddleocr-js, layout_detector merges cells horizontally to spot the header band;
    # switch back to raw unmerged cell boxes inside those y-spans so column x-centers stay exact.
    if ocr_result.engine == "paddleocr-js" and header_region:
        hy0, hy1 = header_region.bbox[1] - 4, header_region.bbox[3] + 4
        by0, by1 = body_region.bbox[1] - 4, body_region.bbox[3] + 4
        raw_hdr_lines = [
            ln for ln in ocr_result.lines
            if hy0 <= (ln.bbox[1] + ln.bbox[3]) / 2 <= hy1
            and not re.search(r"@|\b(?:email|e\.?\s*way|vehicle|p\.?\s*slip|no\.?\s*&\s*date)\b|^\d{5}\s*\[", ln.text, re.I)
            and not re.fullmatch(r"[A-Z]{2,}\s*-\s*[A-Z]", ln.text.strip())
        ]
        hdr_ids = {id(ln) for ln in raw_hdr_lines}
        hdr_max_cy = max(((ln.bbox[1] + ln.bbox[3]) / 2 for ln in raw_hdr_lines), default=by0)
        raw_body_lines = [
            ln for ln in ocr_result.lines
            if id(ln) not in hdr_ids
            and max(by0, hdr_max_cy + 8) <= (ln.bbox[1] + ln.bbox[3]) / 2 <= by1
            and ln.text.strip()
            and not NON_ITEM_LINE_RE.search(ln.text.strip())
        ]
        header_lines_for_bands = raw_hdr_lines or header_region.lines
        ordered_lines = raw_body_lines
    else:
        header_lines_for_bands = header_region.lines if header_region else []
        ordered_lines = [
            ln for ln in body_region.lines
            if ln.text.strip() and not NON_ITEM_LINE_RE.search(ln.text.strip())
        ]

    bands = detect_column_bands(header_lines_for_bands) if header_lines_for_bands else []
    table_left = header_region.bbox[0] if header_region else body_region.bbox[0]

    # When the header shows left-to-right page tilt (e.g. 'Sr.' at y=423 vs 'Total' at y=457),
    # de-skew each OCR line's vertical center linearly before clustering into serial-anchored rows.
    slope = 0.0
    if header_lines_for_bands:
        left_hdrs = [l for l in header_lines_for_bands if re.match(r"^(sr\.?|s\.?no\.?|no\.?)$", l.text.strip(), re.I)]
        right_hdrs = [l for l in header_lines_for_bands if re.match(r"^(total|net\s*value|net\s*amount|amount)$", l.text.strip(), re.I)]
        if left_hdrs and right_hdrs:
            lx = sum((l.bbox[0] + l.bbox[2]) / 2 for l in left_hdrs) / len(left_hdrs)
            ly = sum((l.bbox[1] + l.bbox[3]) / 2 for l in left_hdrs) / len(left_hdrs)
            rh = max(right_hdrs, key=lambda l: l.bbox[2])
            rx = (rh.bbox[0] + rh.bbox[2]) / 2
            ry = (rh.bbox[1] + rh.bbox[3]) / 2
            dx = rx - lx
            if dx > 300:
                slope = max(-0.08, min(0.08, (ry - ly) / dx))

    def deskew_y(ln: OcrLine) -> float:
        cx = (ln.bbox[0] + ln.bbox[2]) / 2
        cy = (ln.bbox[1] + ln.bbox[3]) / 2
        return cy - slope * (cx - table_left)

    # Header-slope row clustering when serials sit cleanly in the leftmost band.
    if bands and abs(slope) > 0.005:
        serial_anchors = sorted(
            [(s, deskew_y(ln), ln) for ln in ordered_lines if (s := _is_new_row_start(ln, bands, table_left=table_left)) is not None],
            key=lambda item: item[1],
        )
        if len(serial_anchors) >= 2:
            # Assign each OCR line to at most ONE nearest serial anchor (never duplicating a cell into two rows)
            # and keep distant subtotal rows outside the half-pitch tolerance.
            assigned: dict[int, list[OcrLine]] = {i: [] for i in range(len(serial_anchors))}
            typical_pitch = sorted(
                serial_anchors[i + 1][1] - serial_anchors[i][1] for i in range(len(serial_anchors) - 1)
            )[0]
            max_dist = min(14.0, max(10.0, typical_pitch * 0.58))
            for ln in ordered_lines:
                ay_ln = deskew_y(ln)
                best_i = min(range(len(serial_anchors)), key=lambda i: abs(ay_ln - serial_anchors[i][1]))
                if abs(ay_ln - serial_anchors[best_i][1]) <= max_dist:
                    assigned[best_i].append(ln)
            return [
                _merge_block_into_row(
                    assigned[i], bands, page_number=ocr_result.page_number, photo_id=photo_id, row_number=serial_anchors[i][0],
                )
                for i in range(len(serial_anchors))
            ]

    blocks: list[tuple[int | None, list[OcrLine]]] = []
    current_serial: int | None = None
    current_block: list[OcrLine] = []

    for ln in ordered_lines:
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
            # Skip wrapped header continuation lines before the first serial (e.g. "Rate (in Rs) % %").
            if re.fullmatch(r"(?:rate|\(in\s*rs\)|%|rs|amt|amount|qty|disc|taxable|value|cgst|sgst|igst|total|no\.?|\s)+", ln.text.strip(), re.I):
                continue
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



def _printed_tax_inclusive_value(result, row, item):
    """Check a single-product table against an explicit rightmost Total Value column."""
    from backend.validation import to_decimal
    if (not item.batch_number or row.batch_number_raw != item.batch_number
            or row.expiry_date_raw != item.expiry_date or not row.bbox):
        return None
    base = to_decimal(item.taxable_value)
    taxes = [to_decimal(v) for v in (item.cgst_amount, item.sgst_amount, item.igst_amount) if v]
    if (not base or base <= 0 or to_decimal(item.net_amount) != base or None in taxes or sum(taxes) <= 0):
        return None
    headers = [l for l in result.lines if l.text.strip().casefold() == "total value"
               and l.bbox[0] > .75 * result.width and l.bbox[3] < row.bbox[1]]
    if len(headers) != 1:
        return None
    left, top, right, bottom = headers[0].bbox
    height = bottom - top
    aligned = [line for line in result.lines if line.confidence >= .9
               and left <= (line.bbox[0] + line.bbox[2]) / 2 <= right
               and row.bbox[1] <= line.bbox[1] <= row.bbox[3] + height
               and to_decimal(line.text) is not None]
    if aligned:
        first = min(aligned, key=lambda line: line.bbox[1])
        if to_decimal(first.text) == base + sum(taxes):
            return first.text.strip()
    return None


def reconcile_trade_prices(items, result: OcrPageResult) -> bool:
    """Distinguish printed unit trade prices from extended TP/PTR values and fill missing PTR from exact OCR cells."""
    from backend.validation import to_decimal

    if not items:
        return False
    labels = {re.sub(r"\s+", "", line.text.upper()) for line in result.lines}
    extended = {"TRADE", "TP/PTRVALUE", "PTS"}.issubset(labels)
    has_tp = any(re.fullmatch(r"PTR|(?:PRICE)?T\.?P\.?", lab) for lab in labels)
    if not extended and "RATE/PTS" not in labels and not has_tp and "TOTALVALUE" not in labels:
        return False
    rows = _cell_rows(result, None)
    if not rows or len(rows) != len(items):
        return False
    changed = False
    if len(items) == 1:
        value = _printed_tax_inclusive_value(result, rows[0], items[0])
        if value:
            items[0].net_amount = value
            changed = True
    # A complete column can corroborate a price copied from another product.
    # Require both readers to agree on that other product's batch and unit price.
    confirmed = {to_decimal(r.ptr_raw) for r, it in zip(rows, items)
                 if it.batch_number and it.batch_number == r.batch_number_raw
                 and to_decimal(it.ptr) == to_decimal(r.ptr_raw)}
    for row, item in zip(rows, items):
        rate, ptr = to_decimal(item.billing_rate), to_decimal(item.ptr)
        same_batch = item.batch_number and row.batch_number_raw == item.batch_number
        ocr_ptr = to_decimal(row.ptr_raw)
        if (same_batch and ptr and ptr in confirmed and rate and ocr_ptr
                and ptr < rate <= ocr_ptr <= (to_decimal(item.mrp) or 0)
                and row.expiry_date_raw == item.expiry_date and to_decimal(row.pts_raw) == rate
                and row.invoice_quantity_raw and to_decimal(row.invoice_quantity_raw) == to_decimal(item.paid_quantity)
                and row.ocr_confidence >= .9):
            item.ptr = row.ptr_raw
            ptr = ocr_ptr
            changed = True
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


def reconcile_subtotal_folded_rows(items, result: OcrPageResult) -> bool:
    """Repair Vision rows that folded an unlabeled section subtotal when a unique OCR row satisfies exact math."""
    from decimal import Decimal
    from backend.validation import to_decimal

    if not items:
        return False
    ocr_rows = extract_table_rows_from_ocr(result, photo_id=None)
    if not ocr_rows:
        return False
    by_batch: dict[str, list[StructuredMedicineRow]] = {}
    for orow in ocr_rows:
        if orow.batch_number_raw:
            by_batch.setdefault(orow.batch_number_raw.strip(), []).append(orow)

    changed = False
    for item in items:
        batch = (item.batch_number or "").strip()
        matches = by_batch.get(batch) or []
        if len(matches) != 1:
            continue
        orow = matches[0]
        if item.row_number is not None and orow.row_number is not None and item.row_number != orow.row_number:
            continue
        oq = to_decimal(orow.invoice_quantity_raw)
        or_ = to_decimal(orow.billing_rate_raw)
        ot = to_decimal(orow.taxable_value_raw)
        if not oq or oq <= 0 or not or_ or or_ <= 0 or not ot or ot <= 0:
            continue
        if abs(oq * or_ - ot) > Decimal("0.05"):
            continue
        on = to_decimal(orow.net_amount_raw)
        if on is not None:
            oc = to_decimal(orow.cgst_amount_raw) or Decimal("0")
            os_ = to_decimal(orow.sgst_amount_raw) or Decimal("0")
            oi = to_decimal(orow.igst_amount_raw) or Decimal("0")
            if abs(ot + oc + os_ + oi - on) > Decimal("0.05"):
                continue

        vq = to_decimal(item.paid_quantity or item.invoice_quantity)
        vr = to_decimal(item.billing_rate)
        vt = to_decimal(item.taxable_value)
        if vq is None or vr is None or vt is None or oq == vq or abs(or_ - vr) > Decimal("0.01"):
            continue
        if abs(vq * vr - vt) <= Decimal("0.10"):
            continue
        zero_or_none = (None, Decimal("0"))
        if to_decimal(item.discount_percent) not in zero_or_none:
            continue
        if to_decimal(orow.discount_percent_raw) not in zero_or_none or to_decimal(orow.discount_amount_raw) not in zero_or_none:
            continue
        v_disc_amt = to_decimal(item.discount_amount)
        if v_disc_amt not in zero_or_none and abs(v_disc_amt - vr) > Decimal("0.01"):
            continue

        item.invoice_quantity = orow.invoice_quantity_raw
        item.paid_quantity = orow.invoice_quantity_raw
        item.taxable_value = orow.taxable_value_raw
        if v_disc_amt is not None and abs(v_disc_amt - vr) <= Decimal("0.01"):
            item.discount_amount = None
        if orow.cgst_amount_raw:
            item.cgst_amount = orow.cgst_amount_raw
        if orow.sgst_amount_raw:
            item.sgst_amount = orow.sgst_amount_raw
        if orow.igst_amount_raw:
            item.igst_amount = orow.igst_amount_raw
        if orow.net_amount_raw:
            item.net_amount = orow.net_amount_raw
        item.warnings = list(item.warnings or []) + [
            "Amounts repaired from OCR row (matched Qty × Rate = Taxable) after Vision aggregated a subtotal."
        ]
        changed = True
    return changed


def printed_total_quantity(result: OcrPageResult) -> str | None:
    """Only a labelled total, never a Qty header or a bare section total."""
    pattern = re.compile(r"\btotal\s*[-:>]*\s*(?:qty\.?|quantity)\s*:?\s*(\d{1,8})(?![.,\d])\b", re.I)
    values = {v for line in result.lines if line.confidence >= .9
              for v in pattern.findall(line.text)}
    return next(iter(values)) if len(values) == 1 else None


def rate_repair_candidates(items, result):
    """Propose a correction when a printed rate was shifted into the discount column."""
    from backend.validation import to_decimal as number
    by_batch = {}
    for row in extract_table_rows_from_ocr(result, photo_id=None):
        if row.batch_number_raw:
            by_batch.setdefault(row.batch_number_raw, []).append(row)
    candidates = []
    for index, item in enumerate(items):
        matches = by_batch.get(item.batch_number, [])
        if len(matches) != 1 or not item.row_number:
            continue
        row = matches[0]
        if row.row_number != item.row_number or row.ocr_confidence < .9:
            continue
        if (not item.expiry_date or item.expiry_date != row.expiry_date_raw
                or not row.hsn_code_raw or (item.hsn_code or item.material_code) != row.hsn_code_raw):
            continue
        if any(v and number(v) != 0 for v in (item.bonus_quantity, row.bonus_quantity_raw,
                item.discount_percent, row.discount_percent_raw, row.discount_amount_raw)):
            continue
        qty, rate, taxable, net, old_qty, old_rate = map(number, (
            row.invoice_quantity_raw, row.billing_rate_raw, row.taxable_value_raw, row.net_amount_raw,
            item.paid_quantity or item.invoice_quantity, item.billing_rate))
        if any(v is None or v <= 0 for v in (qty, rate, taxable, net, old_qty, old_rate)):
            continue
        if (qty == old_qty or old_rate == rate or qty * rate != taxable
                or number(item.discount_amount) != rate or number(item.taxable_value) != taxable
                or not number(item.ptr) or not number(item.mrp)
                or number(item.net_amount) != net or number(item.ptr) != number(row.ptr_raw)
                or number(item.mrp) != number(row.mrp_raw) or old_qty * old_rate == taxable):
            continue
        tax = sum(number(v) or 0 for v in (row.cgst_amount_raw, row.sgst_amount_raw, row.igst_amount_raw))
        if net != taxable + tax or any(
            number(getattr(item, key)) != number(getattr(row, key + "_raw"))
            for key in ("cgst_amount", "sgst_amount", "igst_amount")
        ):
            continue
        candidates.append(dict(index=index, quantity=row.invoice_quantity_raw, rate=row.billing_rate_raw))
    return candidates


def reconcile_invoice_quantity(pages):
    """Accept one unique, independently reconciled correction across a complete invoice."""
    from backend.validation import to_decimal as number
    proposals = [(page, identity, c) for page, identity, meta in pages
                 for c in meta.get("rate_candidates", [])]
    if len(proposals) != 1:
        return
    page, identity, candidate = proposals[0]
    if (any(p.total_pages != len(pages) or p.page_number != n for n, (p, _, _) in enumerate(pages, 1))
            or not pages[-1][1].get("printed_quantity")):
        return
    expected = number(pages[-1][1]["printed_quantity"])
    rows = [row for p, _, _ in pages for row in p.items]
    quantities = [number(r.paid_quantity or r.invoice_quantity) for r in rows]
    if (None in quantities or any(r.bonus_quantity and number(r.bonus_quantity) != 0 for r in rows)
            or any(r.invoice_quantity and r.paid_quantity and number(r.invoice_quantity) != number(r.paid_quantity)
                   for r in rows)):
        return
    item = page.items[candidate["index"]]
    before = number(item.paid_quantity or item.invoice_quantity)
    if sum(quantities) - before + number(candidate["quantity"]) != expected:
        return
    identity["quantity_repair"] = dict(row=item.row_number, old_qty=str(before), old_rate=item.billing_rate,
                                       quantity=candidate["quantity"], rate=candidate["rate"])
    item.invoice_quantity = item.paid_quantity = candidate["quantity"]
    item.billing_rate = candidate["rate"]
    item.discount_amount = None
