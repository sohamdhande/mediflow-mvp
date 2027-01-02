"""Interpret column positions, independently of supplier names and product codes."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from decimal import Decimal

from backend.schemas import ExtractedMedicineRow, SinglePageResponse, TableGridResponse
from backend.validation import to_decimal

FIELDS = tuple(k for k in ExtractedMedicineRow.model_fields if k not in ("source_page", "confidence", "warnings"))
CHOICES = (*FIELDS, "gross", "trade_unit", "rate_pts", "ignore")
_LABELS = {
    "row_number": "sr no|sr|s no|sl no|serial no|serial|no|#",
    "material_code": "code|product code|mat code|item code|material|material code|fg code|sku",
    "item_name": "description|description of goods|product|product name|medicine|item|item name|particulars|medicine name|product description",
    "hsn_code": "hsn|hsn code|hsn sac|hsn no",
    "manufacturer_name": "mfr|mfg|mfg co|mfr name|mfg name|manufacturer|manufacturer details|company|mfgr",
    "pack": "pack|packing|uom pack|pack size|size",
    "batch_number": "batch|batch no|batch number|b no|lot no|batch code",
    "manufacturing_date": "mfg date|mfg dt|mfd|manufacturing date|mfg month",
    "expiry_date": "expiry|exp|expiry date|exp date|expiry dt|exp dt|use before",
    "invoice_quantity": "invoice qty|invoice quantity|total qty|total quantity",
    "paid_quantity": "paid qty|paid quantity|qty|quantity|sale qty|sold qty|billed qty|qty billed|qty uom|billed|sale quantity|bill qty",
    "bonus_quantity": "free|free qty|qty free|bonus|bonus qty|scheme qty|sch qty",
    "ptr": "ptr|price tp|tp|trade price|price to retailer|ptr unit",
    "pts": "pts|price to stockist|pts unit",
    "trade_unit": "trade price unit|trade price per unit",
    "rate_pts": "rate pts|pts rate",
    "billing_rate": "rate|rate unit|unit rate|sale rate|billing rate|bill rate|price sp|sp|rate per unit|price unit|base rate",
    "purchase_rate": "purchase rate|pur rate",
    "mrp": "mrp|mrp pack|mrp incl|mrp unit|mrp per unit|mrp per pack|rev mrp|revised mrp|new mrp",
    "discount_percent": "disc %|discount %|trade disc %|trade discount %|disc rate|discount rate",
    "discount_amount": "disc amt|discount amt|disc amount|discount amount|trade discount|discount|sch disc in rs|disc rs",
    "taxable_value": "taxable|taxable value|taxable amt|taxable amount|assessable value|taxable val",
    "net_amount": "net amount|net value|net amt|net|amount incl gst|total incl gst|line total",
    "gross": "gross|gross amt|gross amount|gross value|tp ptr value|basic value|amount before discount",
    "ignore": "old mrp|mrp old|div|division|div code|mfg loc code|cat|category|total gst|price to stockist with tax",
}


def normalize(title):
    text = unicodedata.normalize("NFKC", title).casefold().replace(".", "")
    return re.sub(r"[^\w%#]+", " ", text.replace("_", " ").replace("%", " % ")).strip()


_LOOKUP = {label: field for field, labels in _LABELS.items() for label in labels.split("|")}


def fingerprint(titles):
    # Ordered and positional. Repeated headings and '%' must survive.
    return hashlib.sha256(json.dumps([normalize(t) for t in titles]).encode()).hexdigest()


# OCR can lose spaces around abbreviations. Collapse spacing for lookup only,
# retaining the original layout fingerprint and rejecting ambiguous spellings.
_COMPACT: dict[str, set[str]] = {}
for _label, _field in _LOOKUP.items():
    _COMPACT.setdefault(_label.replace(" ", ""), set()).add(_field)


def _infer(title):
    if title.startswith("description "):
        return "item_name"
    if title.endswith("price to retailer"):
        return "ptr"
    if title.endswith("price to stockist"):
        return "pts"
    if title.startswith("mrp ") and title.endswith(" mrp"):
        return "mrp"
    gst = re.fullmatch(r"(cgst|sgst|igst)(?: (?:utgst|igst))? (.+)", title)
    if gst:
        if gst[2] in ("%", "rate", "rate%", "rate %", "in %"):
            return gst[1] + "_rate"
        if gst[2] in ("amount", "amt", "value", "total value", "rs"):
            return gst[1] + "_amount"
    if title in _LOOKUP:
        return _LOOKUP[title]
    matches = _COMPACT.get(title.replace(" ", ""))
    return next(iter(matches)) if matches and len(matches) == 1 else None


def map_header_titles(titles):
    labels = [normalize(t) for t in titles]
    keys = [_infer(t) for t in labels]
    for i, title in enumerate(labels):
        if title == "uom":
            keys[i] = "ignore" if "pack" in keys else "pack"
        if title == "net rate" and ("taxable_value" in keys or "net_amount" in keys):
            keys[i] = "ignore"
        if title in ("value", "amount", "total", "total value"):
            if "taxable_value" in keys and i < keys.index("taxable_value"):
                keys[i] = "gross"
            elif "taxable_value" in keys or "gross" in keys or title == "total value":
                keys[i] = "net_amount"
            elif "total value" in labels and i < labels.index("total value"):
                keys[i] = "taxable_value"
            else:
                keys[i] = "net_amount"
        if title in ("cgst", "sgst", "igst"):
            keys[i] = title + "_rate" if all(t in labels for t in ("cgst", "sgst", "igst")) else None
    return keys


def _resolve_net_columns(grid, keys):
    """Distinguish unit net rate from tax-inclusive line total by independent arithmetic."""
    candidates = [i for i, k in enumerate(keys) if k == "net_amount"]
    required = ("taxable_value", "paid_quantity", "item_name")
    if len(candidates) != 2 or any(keys.count(k) != 1 for k in required):
        return
    tax = [i for i,k in enumerate(keys) if k in ("cgst_amount", "sgst_amount", "igst_amount")]
    if not tax or len({keys[i] for i in tax}) != len(tax):
        return
    base, qty, name = map(keys.index, required)
    possible = []
    for total, unit in (candidates, candidates[::-1]):
        support = 0
        for cells in grid.rows:
            if not (cells[name] or "").strip():
                continue
            amount, rate, value, count = [to_decimal(cells[i]) for i in (total, unit, base, qty)]
            taxes = [to_decimal(cells[i]) for i in tax if (cells[i] or "").strip()]
            if None in (amount, rate, value, count, *taxes) or count <= 0 or value <= 0:
                break
            if (abs(amount - value - sum(taxes)) > Decimal("0.02")
                    or abs(rate * count - value) > Decimal("0.02")):
                break
            if amount != rate and sum(taxes) > 0 and count > 1:
                support += 1
        else:
            if support >= 2:
                possible.append(unit)
    if len(possible) == 1:
        keys[possible[0]] = "ignore"


def exclude_section_totals(page, grid, keys, previous):
    """Exclude only anonymous summary rows matching a trailing run of actual products.

    A section can start on an earlier page of this invoice. Never infer a total
    solely from a missing name, a shared price or an apparently large value.
    """
    if ambiguous(keys) or len(page.items) != len(grid.rows):
        return []
    allowed = {"paid_quantity", "invoice_quantity", "taxable_value", "gross", "net_amount",
               "cgst_amount", "sgst_amount", "igst_amount", "discount_percent", "discount_amount"}
    prior = list(previous)
    kept, skipped = [], []
    for i, (row, cells) in enumerate(zip(page.items, grid.rows)):
        values = {k: to_decimal(v) for k, v in zip(keys, cells) if (v or "").strip()}
        if (values.keys() <= allowed and None not in values.values()
                and not values.get("discount_percent") and not values.get("discount_amount")
                and _matches_section(values, prior)):
            skipped.append(i)
            prior.clear()
            continue
        kept.append(row)
        prior.append(row.model_dump())
    if skipped:
        if page.printed_row_count == len(page.items):
            page.printed_row_count = len(kept)
        page.items = kept
    return skipped


def _matches_section(values, prior):
    qty = "paid_quantity" if "paid_quantity" in values else "invoice_quantity"
    target = {k: v for k, v in values.items() if k not in ("gross", "discount_percent", "discount_amount")}
    if "gross" in values:
        if values.get("taxable_value", values["gross"]) != values["gross"]:
            return False
        target["taxable_value"] = values["gross"]
    if (target.get(qty, 0) <= 0 or target.get("net_amount", 0) <= 0
            or target.get("taxable_value", 0) <= 0):
        return False
    sums = dict.fromkeys(target, Decimal(0))
    for n, item in enumerate(reversed(prior), 1):
        if not item.get("item_name") or not (item.get("batch_number") or item.get("material_code")):
            return False
        for key in target:
            v = to_decimal(item.get(key))
            if v is None or v < 0:
                return False
            sums[key] += v
        if sums == target:
            return n >= 2
        if sums[qty] >= target[qty]:
            return False
    return False


def ambiguous(keys):
    counts = Counter(keys)
    return [i for i, k in enumerate(keys) if not k or k != "ignore" and counts[k] > 1]


def _separate_dates(row, keys):
    """Only split two complete month/year cells when both headings are adjacent."""
    from backend.critical_fields import parse_date_preserve_raw
    dates = ("manufacturing_date", "expiry_date")
    if any(keys.count(k) != 1 for k in dates) or abs(keys.index(dates[0]) - keys.index(dates[1])) != 1:
        return
    if sum(bool(row.get(k)) for k in dates) != 1:
        return
    parts = (row.get(dates[0]) or row.get(dates[1])).split()
    if len(parts) != 2:
        return
    pair = dict(zip(sorted(dates, key=keys.index), parts))
    made, expiry = (parse_date_preserve_raw(pair[k])["normalized"] for k in dates)
    if made and expiry and len(made) == len(expiry) == 7 and made < expiry:
        row.update(pair)


def _clear_repeated_rate(row, grid, cells, keys):
    """A duplicated unit rate cannot be a deduction if the full gross remains taxable."""
    positions = [i for i, title in enumerate(grid.table_headers)
                 if keys[i] == "ignore" and normalize(title) == "net rate"]
    if len(positions) != 1 or not row.get("discount_amount"):
        return
    rate = to_decimal(row.get("billing_rate"))
    qty = to_decimal(row.get("paid_quantity") or row.get("invoice_quantity"))
    gross = to_decimal(row.get("gross"))
    if (rate and rate > 0 and qty and qty > 1 and rate * qty == gross == to_decimal(row.get("taxable_value"))
            and rate == to_decimal(row["discount_amount"]) == to_decimal(cells[positions[0]])
            and to_decimal(row.get("discount_percent", "0")) == 0):
        del row["discount_amount"]


def convert(grid: TableGridResponse, keys: list) -> SinglePageResponse:
    if len(keys) != len(grid.table_headers) or any(k is not None and k not in CHOICES for k in keys):
        raise ValueError("Invalid invoice column mapping")
    uncertain = set(ambiguous(keys))
    rows = []
    skipped = 0
    tax_summary = (not uncertain and "taxable_value" in keys
                   and any(k.startswith(("cgst_", "sgst_", "igst_")) for k in keys)
                   and all(k.startswith(("cgst_", "sgst_", "igst_")) or k == "taxable_value" for k in keys))
    for cells in grid.rows:
        row = {k: v.strip() for i, (k, v) in enumerate(zip(keys, cells))
               if i not in uncertain and k != "ignore" and v and v.strip()}
        # Tax-only grids on summary pages are not merchandise. Ambiguous cells
        # stay available in the original grid for operator mapping.
        if row and tax_summary:
            skipped += 1
            continue
        if not row and not uncertain:
            raise ValueError("No usable columns for a printed row")
        warnings = []
        serial = row.get("row_number")
        if serial and (not re.fullmatch(r"\d{1,6}\.?", serial) or not int(serial.rstrip("."))):
            warnings.append("Check printed row number " + serial)
            row.pop("row_number")
        for key, dest in (("trade_unit", "ptr"), ("rate_pts", "pts")):
            price = row.pop(key, None)
            if price:
                row.setdefault(dest, price)
                row.setdefault("billing_rate", price)
        if not row.get("billing_rate") and row.get("pts"):
            row["billing_rate"] = row["pts"]
        qty = row.get("paid_quantity") or row.get("invoice_quantity")
        if qty and (not row.get("bonus_quantity") or to_decimal(row["bonus_quantity"]) == 0):
            row.setdefault("paid_quantity", qty)
            row.setdefault("invoice_quantity", qty)
        _separate_dates(row, keys)
        _clear_repeated_rate(row, grid, cells, keys)
        gross = row.pop("gross", None)
        if gross and row.get("billing_rate") and qty:
            q, rate, total = map(to_decimal, (qty, row["billing_rate"], gross))
            if None not in (q, rate, total) and abs(q * rate - total) > Decimal("0.05"):
                warnings.append(f"Check quantity and rate against printed gross {gross}.")
        if "net_amount" not in keys and row.get("taxable_value"):
            row["net_amount"] = row["taxable_value"]
        rows.append(ExtractedMedicineRow(**row, source_page=1, warnings=warnings))
    count = grid.printed_row_count
    if skipped and count == len(grid.rows):
        count -= skipped
    return SinglePageResponse(doc_type="totals" if skipped and not rows else grid.doc_type,
                              page_number=grid.page_number, total_pages=grid.total_pages, header=grid.header,
                              printed_row_count=count, items=rows, warnings=grid.warnings)


def layout_for(grid):
    from backend import db
    titles = grid.table_headers
    keys = map_header_titles(titles)
    _resolve_net_columns(grid, keys)
    for index, key in enumerate(keys):
        if key is None and not any((row[index] or "").strip() for row in grid.rows):
            keys[index] = "ignore"
    gstin = (grid.header.supplier_gstin or "").strip().upper()
    layout_id = fingerprint(titles)
    with db.get_conn() as conn:
        saved = conn.execute("SELECT mapping FROM invoice_layouts WHERE gstin=? AND fingerprint=?",
                             (gstin, layout_id)).fetchone()
    if saved:
        keys = json.loads(saved[0])
        for i, key in enumerate(keys):
            if key is None and not any((row[i] or "").strip() for row in grid.rows):
                keys[i] = "ignore"
    return dict(fingerprint=layout_id, titles=titles, keys=keys, confirmed=bool(saved),
                sample=grid.rows[0] if grid.rows else [], unresolved=ambiguous(keys))
