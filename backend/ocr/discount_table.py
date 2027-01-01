"""Independent check for SALE QTY / VALUE / DISC % / DISC AMOUNT / NET VALUE tables."""
from __future__ import annotations

import logging
import os
import re
import subprocess
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from threading import BoundedSemaphore

from PIL import Image

from backend.ocr.tesseract_engine import TesseractOcrEngine
from backend.validation import to_decimal

logger = logging.getLogger(__name__)

# OCR sometimes sees the last decimal point as a comma or merges `6,845.00` into `6.84500`.
# Accept those variants ONLY inside a complete row that passes all three independent
# Decimal arithmetic proofs (price*qty==gross, gross-discount==net, round(gross*pct/100)==discount).
# Never apply this to identifiers.
_MONEY = r"(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d{2}|\d{2})"
_NOISE = r"(?:[»«—–\-~|©=]+\s*)*"
_ROW = re.compile(
    rf"(?<![\d.,]){_NOISE}({_MONEY})\s+{_NOISE}(\d+)\s+{_NOISE}({_MONEY})\s+"
    rf"{_NOISE}(\d+(?:\.\d+)?)\s+{_NOISE}({_MONEY})\s+"
    rf"(?:\d+(?:[.,]\d+)?\s*%\s+){{2,3}}{_NOISE}({_MONEY})[}})\]|]*$"
)
# Printed alphanumeric product code immediately before an 8-digit HSN (e.g. "FG000258 30042019").
# Tolerates OCR turning `0` into `O` only if repaired against existing digits — here keep exact printed chars
# unless clearly a single prefix code right before HSN.
_CODE_BEFORE_HSN = re.compile(r"\b([A-Z]{2,4}\d{5,8})\s+(\d{6,9})\b")
_CENT = Decimal("0.01")
# Bound peak image and Tesseract memory across concurrent AI requests.
_SECOND_READ = BoundedSemaphore(1)


def _money(token: str) -> Decimal:
    return Decimal(re.sub(r"[.,]", "", token)) / 100


def _key(text: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _read_line(text: str):
    match = _ROW.search(text.strip())
    if not match:
        return None
    price_s, qty_s, gross_s, pct_s, discount_s, net_s = match.groups()
    money_tokens = (price_s, gross_s, discount_s, net_s)
    # Allow 1-2 dropped decimal dots (e.g. `144747`, `415780`) only when other columns still show
    # decimals/commas and all three independent Decimal proofs below succeed.
    if any(len(re.sub(r"[.,]", "", tok)) < 3 for tok in money_tokens):
        return None
    if sum("." in tok or "," in tok for tok in money_tokens) < 2:
        return None
    price, gross, discount, net = map(_money, (price_s, gross_s, discount_s, net_s))
    qty = Decimal(qty_s)
    pct = Decimal(pct_s)
    if not (0 < pct < 100 and price > 0 and qty > 0):
        return None
    if price * qty != gross or gross - discount != net:
        return None
    if (gross * pct / 100).quantize(_CENT, rounding=ROUND_HALF_UP) != discount:
        return None
    prefix = text[:match.start()]
    code_match = _CODE_BEFORE_HSN.search(prefix)
    # Capture both the product code and adjacent HSN digits so an HSN placed in material_code
    # is detected even when the AI left hsn_code blank or mis-assigned.
    code = code_match.group(1) if code_match else None
    ocr_hsn = code_match.group(2) if code_match else None
    return _key(prefix), gross, {
        "paid_quantity": qty_s, "invoice_quantity": qty_s, "billing_rate": f"{price:.2f}",
        "discount_percent": pct_s, "discount_amount": f"{discount:.2f}",
        "taxable_value": f"{net:.2f}", "net_amount": f"{net:.2f}",
    }, (code, ocr_hsn)


def reconcile_table(parsed, lines: list[str]) -> bool:
    """Require a one-to-one match, in order, with a printed footer before using OCR."""
    items = parsed.items
    rows = [row for line in lines if (row := _read_line(line))]
    if len(rows) < 2 or len(rows) != len(items):
        return False
    for index, item in enumerate(items):
        if (item.invoice_quantity and item.paid_quantity
                and to_decimal(item.invoice_quantity) != to_decimal(item.paid_quantity)):
            return False
        bonus_dec = to_decimal(item.bonus_quantity)
        disc_dec = to_decimal(item.discount_percent)
        if bonus_dec is not None and bonus_dec != 0:
            # Sideways/dense reads sometimes map DISC % into bonus_quantity with discount_percent=0/null.
            # Permit repair only when bonus_quantity matches the OCR-verified discount_percent exactly.
            ocr_pct = Decimal(rows[index][2]["discount_percent"])
            if not (disc_dec in (None, 0) and bonus_dec == ocr_pct):
                return False
        # Unique anchors must agree. A matching batch alone must never mask a
        # material code or product name that positively identifies another row.
        locations = set()
        for field in (item.item_name, item.batch_number, item.material_code):
            key = _key(field)
            if len(key) < 5 or key == _key(item.hsn_code):
                continue
            hits = [i for i, row in enumerate(rows) if key in row[0]]
            if len(hits) == 1:
                locations.add(hits[0])
        if locations != {index}:
            return False
    gross = sum(r[1] for r in rows)
    base = sum(Decimal(r[2]["net_amount"]) for r in rows)
    footer = [list(map(_money, [m for m in re.findall(_MONEY, line) if "." in m or "," in m])) for line in lines
              if re.search(r"\b(?:sub\s*)?total\b", line, re.I)]
    if not any(amounts[:2] == [gross, gross - base] for amounts in footer):
        return False
    # A repeated base in a tax summary also corroborates a smudged subtotal.
    taxes: dict[str, Decimal] = {}
    tax_rates: dict[str, Decimal] = {}
    parsed_tax_lines: list[tuple[str, Decimal, Decimal, Decimal]] = []
    for line in lines:
        match = re.search(rf"\b([CSI]GST)\s+(\d+(?:\.\d+)?)\s*%\s+({_MONEY})\s+({_MONEY})\s*$", line, re.I)
        if match:
            tax, rate_s, amount_s, value_s = match.groups()
            parsed_tax_lines.append((tax.lower(), Decimal(rate_s), _money(amount_s), _money(value_s)))
    for tax, rate, amount, value in parsed_tax_lines:
        if amount == base and abs(base * rate / 100 - value) <= _CENT:
            taxes[tax] = value
            tax_rates[tax] = rate
    # Accept a paired CGST/SGST line with a single-digit OCR glitch in its repeated taxable base
    # when the sibling tax already verified `base` and the printed rate + tax value match exactly.
    for tax, rate, _amount, value in parsed_tax_lines:
        sibling = "sgst" if tax == "cgst" else "cgst" if tax == "sgst" else None
        if (tax not in taxes and sibling in taxes and rate > 0 and tax_rates.get(sibling) == rate
                and (base * rate / 100).quantize(_CENT, rounding=ROUND_HALF_UP) == value):
            taxes[tax] = value
    if not taxes and not any(amounts == [gross, gross - base, base] for amounts in footer):
        return False
    # Filter product codes to the dominant (alpha prefix, total length) shape when a majority exists,
    # preventing an OCR glyph substitution like `FGO000256` from poisoning an `FG\d{6}` table.
    shapes = [
        (re.match(r"[A-Z]+", pair[0]).group(0), len(pair[0]))
        for _, _, _, pair in rows if pair[0]
    ]
    dominant_shape = None
    if shapes:
        shape, count = Counter(shapes).most_common(1)[0]
        if count >= 2 and count * 2 > len(shapes):
            dominant_shape = shape
    for item, (_, _, values, (code, ocr_hsn)) in zip(items, rows):
        old_bonus = to_decimal(item.bonus_quantity)
        if old_bonus is not None and old_bonus != 0 and old_bonus == Decimal(values["discount_percent"]):
            item.bonus_quantity = None
        for key, value in values.items():
            setattr(item, key, value)
        accepted_code = (
            code
            if code and (dominant_shape is None or (re.match(r"[A-Z]+", code).group(0), len(code)) == dominant_shape)
            else None
        )
        mat_key = _key(item.material_code)
        item_is_hsn = bool(
            mat_key and (
                (item.hsn_code and mat_key == _key(item.hsn_code))
                or (ocr_hsn and mat_key == ocr_hsn)
                or (dominant_shape is not None and re.fullmatch(r"\d{8}", mat_key))
            )
        )
        if accepted_code and (not item.material_code or item_is_hsn):
            item.material_code = accepted_code
        elif item_is_hsn:
            # Never leave an HSN code inside material_code after reconciling the table.
            item.material_code = None
    header = parsed.header
    old_cgst = to_decimal(header.cgst_total)
    old_sgst = to_decimal(header.sgst_total)
    if to_decimal(header.taxable_total) in (None, gross, gross - base):
        header.taxable_total = f"{base:.2f}"
    for tax, value in taxes.items():
        field = tax + "_total"
        if to_decimal(getattr(header, field)) in (None, base):
            setattr(header, field, f"{value:.2f}")
    # Clear shifted IGST when CGST/SGST occupied the taxable base and IGST copied that tax figure.
    if ("igst" not in taxes and "cgst" in taxes and "sgst" in taxes
            and to_decimal(header.igst_total) in (taxes["cgst"], taxes["sgst"])
            and (old_cgst == base or old_sgst == base)):
        header.igst_total = None
    # Never infer a payable figure from this page's tax or pre-tax subtotal.
    inv_total = to_decimal(header.invoice_total)
    if inv_total is not None and (
        (inv_total in taxes.values() and base > inv_total)
        or (inv_total == base and sum(taxes.values()) > 0)
    ):
        header.invoice_total = None
    # A document may contain both a PO and a cheque number. Only replace
    # an exact cheque substitution when both labels have unique readings.
    text = "\n".join(lines)
    orders = set(re.findall(r"\bP\.?\s*O\.?\s*NO\.?\s*:\s*([\w/-]+)", text, re.I))
    cheques = set(re.findall(r"\bCHEQUE\s*NO\.?\s*:\s*(\d+)\b", text, re.I))
    if len(orders) == len(cheques) == 1 and header.order_number in cheques:
        header.order_number = orders.pop()
    return True


def verify_discount_page(parsed, image_path: str, meta: dict):
    """Bounded local second read, before grouping and outside any database write."""
    if len(parsed.items) < 2 or not image_path:
        return
    if os.getenv("OCR_ENGINE", "tesseract").strip().lower() in ("off", "none", "disabled"):
        return
    engine = TesseractOcrEngine()
    if not engine.available() or not Path(image_path).is_file():
        return
    try:
        with _SECOND_READ, Image.open(image_path) as source:
            if source.width < 800 or source.width <= source.height:
                logger.info("discount_table check skipped: non-landscape or small image %dx%d", source.width, source.height)
                return
            scale = min(2.5, 4000 / source.width, (10_000_000 / (source.width * source.height)) ** .5)
            size = tuple(max(1, round(v * scale)) for v in source.size)
            with source.convert("L").resize(size, Image.Resampling.LANCZOS) as image:
                tokens = engine._run_tsv(image, psm=6, timeout=30)
        groups = {}
        for row in tokens:
            fields = row.split("\t", 11)
            if len(fields) == 12 and fields[0] == "5":
                groups.setdefault(tuple(fields[2:5]), []).append(fields[-1])
        lines = [" ".join(words) for words in groups.values()]
        if not reconcile_table(parsed, lines):
            matched = sum(1 for line in lines if _read_line(line))
            logger.info("discount_table check skipped (%d/%d rows matched %d AI items)", matched, len(lines), len(parsed.items))
            return
    except (OSError, subprocess.SubprocessError, ArithmeticError, ValueError) as exc:
        logger.warning("discount_table second read failed: %s", type(exc).__name__)
        return
    logger.info("discount_table check repaired %d row(s)", len(parsed.items))
    # Keep the provider response unchanged for audit. Cached page reads need
    # the cross-checked values too, including after an interrupted scan.
    meta["checked_page"] = parsed.model_dump()
