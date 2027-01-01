"""Independent check for SALE QTY / VALUE / DISC % / DISC AMOUNT / NET VALUE tables."""
from __future__ import annotations

import os
import re
import subprocess
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from threading import BoundedSemaphore

from PIL import Image

from backend.ocr.tesseract_engine import TesseractOcrEngine
from backend.validation import to_decimal

# OCR sometimes sees the last decimal point as a comma. Accept it only in a
# complete, independently reconciled row. Never apply this to identifiers.
_MONEY = r"(?:\d{1,3}(?:[.,]\d{3})+|\d+)[.,]\d{2}"
_ROW = re.compile(
    rf"(?<![\d.,])({_MONEY})\s+(\d+)\s+({_MONEY})\s+(\d+(?:\.\d+)?)\s+"
    rf"(?:—\s+)?({_MONEY})\s+(?:\d+(?:[.,]\d+)?\s*%\s+){{2,3}}({_MONEY})[}})\]|]*$"
)
_CENT = Decimal("0.01")
# Bound peak image and Tesseract memory across concurrent AI requests.
_SECOND_READ = BoundedSemaphore(1)


def _money(token):
    return Decimal(re.sub(r"[.,]", "", token)) / 100


def _key(text):
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _read_line(text):
    match = _ROW.search(text.strip())
    if not match:
        return None
    price, qty, gross, pct, discount, net = match.groups()
    price, gross, discount, net = map(_money, (price, gross, discount, net))
    if not (0 < Decimal(pct) < 100 and price > 0 and Decimal(qty) > 0):
        return None
    if price * Decimal(qty) != gross or gross - discount != net:
        return None
    if (gross * Decimal(pct) / 100).quantize(_CENT, rounding=ROUND_HALF_UP) != discount:
        return None
    return _key(text[:match.start()]), gross, {
        "paid_quantity": qty, "invoice_quantity": qty, "billing_rate": f"{price:.2f}",
        "discount_percent": pct, "discount_amount": f"{discount:.2f}",
        "taxable_value": f"{net:.2f}", "net_amount": f"{net:.2f}",
    }


def reconcile_table(parsed, lines):
    """Require a one-to-one match, in order, with a printed footer before using OCR."""
    items = parsed.items
    rows = [row for line in lines if (row := _read_line(line))]
    if len(rows) < 2 or len(rows) != len(items):
        return False
    for index, item in enumerate(items):
        if item.bonus_quantity and to_decimal(item.bonus_quantity) != 0:
            return False
        if (item.invoice_quantity and item.paid_quantity
                and to_decimal(item.invoice_quantity) != to_decimal(item.paid_quantity)):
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
    footer = [list(map(_money, re.findall(_MONEY, line))) for line in lines
              if re.search(r"\b(?:sub\s*)?total\b", line, re.I)]
    if not any(amounts[:2] == [gross, gross - base] for amounts in footer):
        return False
    # A repeated base in a tax summary also corroborates a smudged subtotal.
    taxes = {}
    for line in lines:
        match = re.search(rf"\b([CSI]GST)\s+(\d+(?:\.\d+)?)\s*%\s+({_MONEY})\s+({_MONEY})\s*$", line, re.I)
        if match:
            tax, rate, amount, value = match.groups()
            if _money(amount) == base and abs(base * Decimal(rate) / 100 - _money(value)) <= _CENT:
                taxes[tax.lower()] = _money(value)
    if not taxes and not any(amounts == [gross, gross - base, base] for amounts in footer):
        return False
    for item, (_, _, values) in zip(items, rows):
        for key, value in values.items():
            setattr(item, key, value)
    header = parsed.header
    if to_decimal(header.taxable_total) in (None, gross, gross - base):
        header.taxable_total = f"{base:.2f}"
    for tax, value in taxes.items():
        field = tax + "_total"
        if to_decimal(getattr(header, field)) in (None, base):
            setattr(header, field, f"{value:.2f}")
    # Never infer a payable figure from this page's tax or subtotal.
    if to_decimal(header.invoice_total) in taxes.values() and base > to_decimal(header.invoice_total):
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
                return
            scale = min(2.5, 4000 / source.width, (10_000_000 / (source.width * source.height)) ** .5)
            size = tuple(max(1, round(v * scale)) for v in source.size)
            with source.convert("L").resize(size, Image.Resampling.LANCZOS) as image:
                tokens = engine._run_tsv(image, psm=6, timeout=18)
        groups = {}
        for row in tokens:
            fields = row.split("\t", 11)
            if len(fields) == 12 and fields[0] == "5":
                groups.setdefault(tuple(fields[2:5]), []).append(fields[-1])
        lines = [" ".join(words) for words in groups.values()]
        if not reconcile_table(parsed, lines):
            return
    except (OSError, subprocess.SubprocessError, ArithmeticError, ValueError):
        return
    # Keep the provider response unchanged for audit. Cached page reads need
    # the cross-checked values too, including after an interrupted scan.
    meta["checked_page"] = parsed.model_dump()
