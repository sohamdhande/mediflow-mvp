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
CHOICES = (*FIELDS, "gross", "trade_unit", "rate_pts", "mfg_exp", "qty_free", "ignore")
_LABELS = {
    "row_number": "sr no|sr|s no|sl no|serial no|serial|no|#|sr#|srl|sl|sn|item no|line no",
    "material_code": "code|product code|mat code|item code|material|material code|fg code|sku|p code|prod code|item id|part no|article",
    "item_name": "description|description of goods|product|product name|medicine|item|item name|particulars|medicine name|product description|item description|goods description|drug name|product details|name of product",
    "hsn_code": "hsn|hsn code|hsn sac|hsn no|sac|tariff|hsn code sac",
    "manufacturer_name": "mfr|mfg|mfg co|mfr name|mfg name|manufacturer|manufacturer details|company|mfgr|marketer|mkt|company name|mfd by|mfg by|brand",
    "pack": "pack|packing|uom pack|pack size|size|pkg|unit|units|strip|strip size|packing size|pack uom",
    "batch_number": "batch|batch no|batch number|b no|lot no|batch code|b#|batchid|batch id|lot|lot number",
    "manufacturing_date": "mfg date|mfg dt|mfd|manufacturing date|mfg month|mfd dt|mfg yr|dom|mfd date",
    "expiry_date": "expiry|exp|expiry date|exp date|expiry dt|exp dt|use before|expdt|exp month|best before|doe|expiry month",
    "invoice_quantity": "invoice qty|invoice quantity|total qty|total quantity",
    "paid_quantity": "paid qty|paid quantity|qty|quantity|sale qty|sold qty|billed qty|qty billed|qty uom|billed|sale quantity|bill qty|bill quantity|billed quantity|sale|sold|nos|strips|issue qty|sal qty|qnty",
    "bonus_quantity": "free|free qty|qty free|bonus|bonus qty|scheme qty|sch qty|fr|fr qty|free quantity|scheme|sch|foc|foc qty|bonus quantity",
    "ptr": "ptr|price tp|tp|trade price|price to retailer|ptr unit|p t r|tp unit|trade rate|retailer price",
    "pts": "pts|price to stockist|pts unit|p t s|stockist price|stockist rate",
    "trade_unit": "trade price unit|trade price per unit",
    "rate_pts": "rate pts|pts rate",
    "billing_rate": "rate|rate unit|unit rate|sale rate|billing rate|bill rate|price sp|sp|rate per unit|price unit|base rate|sal rate|s rate|selling rate|unit price|price|rate rs|rate excl gst|rate w o tax",
    "purchase_rate": "purchase rate|pur rate",
    "mrp": "mrp|mrp pack|mrp incl|mrp unit|mrp per unit|mrp per pack|rev mrp|revised mrp|new mrp|m r p|max retail price|mrp rs|printed mrp",
    "discount_percent": "disc %|discount %|trade disc %|trade discount %|disc rate|discount rate|dis %|sch %|scheme %|td %|cd %|discount pct|trade disc pct",
    "discount_amount": "disc amt|discount amt|disc amount|discount amount|trade discount|discount|sch disc in rs|disc rs|dis amt|dis amount|disc val|discount val|td amt|cd amt|less disc|scheme amt|sch amt|sch disc",
    "taxable_value": "taxable|taxable value|taxable amt|taxable amount|assessable value|taxable val|taxable amt rs|net taxable|assessable|base amount|value after disc|after disc|value excl gst",
    "net_amount": "net amount|net value|net amt|net|amount incl gst|total incl gst|line total|total amount|total amt|net payable|payable amt|grand amt|line amount|final amount|net rs",
    "gross": "gross|gross amt|gross amount|gross value|tp ptr value|basic value|amount before discount|gross val|basic amt|basic amount|value before disc",
    "ignore": "old mrp|mrp old|div|division|div code|mfg loc code|cat|category|total gst|price to stockist with tax|cess|cess %|cess amt|tcs|barcode|rack|location|shelf|schedule|sch h|comp|composition",
}
_COMBINED_MFG_EXP_RAW = re.compile(r"\b(?:mfg|mfd|manufactur\w*)(?:\s*(?:dt|date))?\s*[+/&|,-]\s*(?:exp|expiry)(?:\s*(?:dt|date))?\b", re.I)
_COMBINED_QTY_FREE_RAW = re.compile(r"\b(?:paid|bill(?:ed)?|sale)?\s*(?:qty|quantity)\s*[+/&]\s*(?:free|bonus|sch(?:eme)?|fr)(?:\s*(?:qty|quantity))?\b", re.I)
_STRICT_MONTH_YEAR_RE = re.compile(
    r"^(?:\d{1,2}[./-]\d{2,4}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[ ./-]?(?:20)?\d{2})$",
    re.I,
)
_DATE_LIKE_RE = re.compile(
    r"(?:\b\d{1,2}[./-]\d{2,4}(?:[./-]\d{2,4})?\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[ ./-]?(?:20)?\d{2}\b)",
    re.I,
)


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
        if gst[2] in ("%", "rate", "rate%", "rate %", "in %", "pct"):
            return gst[1] + "_rate"
        if gst[2] in ("amount", "amt", "amt rs", "value", "total value", "rs", "in rs"):
            return gst[1] + "_amount"
    if title in _LOOKUP:
        return _LOOKUP[title]
    matches = _COMPACT.get(title.replace(" ", ""))
    return next(iter(matches)) if matches and len(matches) == 1 else None


def map_header_titles(titles):
    labels = [normalize(t) for t in titles]
    keys = []
    for raw_t, norm_t in zip(titles, labels):
        if _COMBINED_MFG_EXP_RAW.search(raw_t or ""):
            keys.append("mfg_exp")
        elif _COMBINED_QTY_FREE_RAW.search(raw_t or ""):
            keys.append("qty_free")
        else:
            keys.append(_infer(norm_t))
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


_FREE_SCHEME_RE = re.compile(r"\b(?:free|bonus|scheme|sch\.?|foc)\b|\b\d{1,3}\s*\+\s*\d{1,3}\b", re.I)
_QTY_TOL = Decimal("0.001")
_MONEY_TOL = Decimal("0.02")


def has_free_or_scheme_cue(headers, keys, rows, warnings=()) -> bool:
    """Return True if any heading, row field, or warning suggests free/bonus/scheme stock."""
    if keys and any(k in ("bonus_quantity", "qty_free") for k in keys):
        return True
    if any(_FREE_SCHEME_RE.search(str(h or "")) for h in (headers or ())):
        return True
    for w in warnings or ():
        if _FREE_SCHEME_RE.search(str(w or "")):
            return True
    for row in rows or ():
        if str(row.get("bonus_quantity") or "").strip():
            return True
        for key in ("item_name", "pack"):
            if _FREE_SCHEME_RE.search(str(row.get(key) or "")):
                return True
        for w in row.get("warnings") or ():
            if _FREE_SCHEME_RE.search(str(w or "")):
                return True
    return False


def line_math_agrees(row: dict, qty: Decimal) -> bool:
    """Verify qty * billing_rate - discount agrees with taxable_value or net_amount."""
    rate = to_decimal(row.get("billing_rate"))
    if qty <= 0 or rate is None or rate <= 0:
        return False
    gross = qty * rate
    disc = to_decimal(row.get("discount_amount"))
    if disc is None:
        disc_pct = to_decimal(row.get("discount_percent")) or Decimal("0")
        disc = gross * disc_pct / Decimal("100")
    expected = gross - disc
    tax = sum((to_decimal(row.get(f"{t}_amount")) or Decimal("0")) for t in ("cgst", "sgst", "igst"))
    taxable = to_decimal(row.get("taxable_value"))
    net = to_decimal(row.get("net_amount"))
    if taxable is not None and abs(expected - taxable) <= _MONEY_TOL:
        return True
    if net is not None and (
        abs(expected - net) <= _MONEY_TOL
        or (tax > 0 and abs(expected + tax - net) <= _MONEY_TOL)
    ):
        return True
    return False


def _header_totals_agree(rows: list[dict], header: dict) -> bool:
    if not rows:
        return False
    taxable_total = to_decimal(header.get("taxable_total"))
    inv_total = to_decimal(header.get("invoice_total"))
    if taxable_total is not None:
        vals = [to_decimal(r.get("taxable_value")) for r in rows]
        if None not in vals and abs(sum(vals, Decimal("0")) - taxable_total) <= _MONEY_TOL:
            return True
    if inv_total is not None:
        nets = [to_decimal(r.get("net_amount")) for r in rows]
        if None not in nets:
            sum_net = sum(nets, Decimal("0"))
            round_off = to_decimal(header.get("round_off")) or Decimal("0")
            footer_tax = sum((to_decimal(header.get(f"{t}_total")) or Decimal("0")) for t in ("cgst", "sgst", "igst"))
            tol = _MONEY_TOL if header.get("round_off") else Decimal("0.50")
            if abs(sum_net + round_off - inv_total) <= tol or abs(sum_net + footer_tax + round_off - inv_total) <= tol:
                return True
    return False


def can_promote_invoice_quantity(
    row: dict,
    *,
    has_layout_headers: bool,
    has_free_scheme: bool,
    printed_quantity_ok: bool | None,
    header_totals_ok: bool,
) -> bool:
    """Only copy invoice_quantity into paid_quantity under strict safety proof."""
    if str(row.get("paid_quantity") or "").strip():
        return False
    if not has_layout_headers or has_free_scheme:
        return False
    inv_qty = to_decimal(row.get("invoice_quantity"))
    if inv_qty is None or inv_qty <= 0:
        return False
    if not line_math_agrees(row, inv_qty):
        return False
    if printed_quantity_ok is not None:
        return printed_quantity_ok
    return header_totals_ok


def promote_group_quantities(conn, group_id: str) -> int:
    """Promote invoice_quantity -> paid_quantity for non-edited rows in a complete grid group."""
    from backend.grouping import detect_missing_pages
    import json as _json

    pages = [
        dict(r, identity=_json.loads(r["identity_json"] or "{}"))
        for r in conn.execute(
            """SELECT ip.page_order, ip.printed_page_number, ip.printed_total_pages, ip.role, p.identity_json, p.is_duplicate_of
               FROM invoice_pages ip JOIN uploaded_photos p ON p.id=ip.photo_id
               WHERE ip.group_id=? ORDER BY ip.page_order ASC""",
            (group_id,),
        ).fetchall()
    ]
    grow = conn.execute("SELECT expected_total_pages, status FROM invoice_groups WHERE id=?", (group_id,)).fetchone()
    if not grow or grow["status"] in ("approved", "exported", "cancelled"):
        return 0
    if detect_missing_pages(pages, grow["expected_total_pages"]):
        return 0
    if conn.execute(
        "SELECT 1 FROM extraction_batches WHERE group_id=? AND status IN ('pending','running','failed')",
        (group_id,),
    ).fetchone():
        return 0
    hrow = conn.execute("SELECT * FROM invoice_headers WHERE group_id=?", (group_id,)).fetchone()
    header = dict(hrow) if hrow else {}
    raw_items = [
        dict(r, warnings=_json.loads(r["row_warnings_json"] or "[]"))
        for r in conn.execute("SELECT * FROM medicine_items WHERE group_id=?", (group_id,)).fetchall()
    ]
    if not raw_items:
        return 0
    invoice_pages = [p for p in pages if p.get("role") == "invoice_page" and not p.get("is_duplicate_of")]
    headers = [t for p in invoice_pages for t in ((p["identity"].get("layout") or {}).get("titles") or ())]
    keys = [k for p in invoice_pages for k in ((p["identity"].get("layout") or {}).get("keys") or ())]
    page_warnings = [w for p in invoice_pages for w in (p["identity"].get("warnings") or ())]
    if not headers or has_free_or_scheme_cue(headers, keys, raw_items, page_warnings):
        return 0
    expected_pqs = {to_decimal(p["identity"].get("printed_quantity")) for p in invoice_pages} - {None}
    printed_qty_ok: bool | None = None
    if expected_pqs:
        eff_qtys = [to_decimal(r.get("paid_quantity") or r.get("invoice_quantity")) for r in raw_items]
        printed_qty_ok = (
            len(expected_pqs) == 1
            and None not in eff_qtys
            and abs(sum(eff_qtys, Decimal("0")) - next(iter(expected_pqs))) <= _QTY_TOL
        )
    header_totals_ok = _header_totals_agree(raw_items, header)
    promoted = 0
    for row in raw_items:
        if row.get("manually_edited"):
            continue
        if can_promote_invoice_quantity(
            row,
            has_layout_headers=True,
            has_free_scheme=False,
            printed_quantity_ok=printed_qty_ok,
            header_totals_ok=header_totals_ok,
        ):
            conn.execute(
                "UPDATE medicine_items SET paid_quantity=? WHERE id=? AND manually_edited=0 AND (paid_quantity IS NULL OR TRIM(paid_quantity)='')",
                (row["invoice_quantity"], row["id"]),
            )
            promoted += 1
    return promoted


def _split_combined_fields(row: dict, raw_titles: list[str], keys: list, warnings: list[str]) -> None:
    from backend.critical_fields import parse_date_preserve_raw

    mfg_exp = row.pop("mfg_exp", None)
    if mfg_exp:
        parts = [p.strip() for p in re.split(r"\s*(?:\n|\||&)\s*|\s+[/-]\s+|\s+", mfg_exp.strip()) if p.strip()]
        if len(parts) == 2:
            made = parse_date_preserve_raw(parts[0])["normalized"]
            exp = parse_date_preserve_raw(parts[1])["normalized"]
            if made and exp and len(made) >= 7 and len(exp) >= 7 and made[:7] < exp[:7]:
                row.setdefault("manufacturing_date", parts[0])
                row.setdefault("expiry_date", parts[1])
            else:
                warnings.append(f"Check combined Mfg/Exp cell '{mfg_exp}'.")
        else:
            warnings.append(f"Check combined Mfg/Exp cell '{mfg_exp}'.")

    qty_free = row.pop("qty_free", None)
    if qty_free:
        m_plus = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*\+\s*(\d+(?:\.\d+)?)\s*", qty_free)
        slash_heading = any(k == "qty_free" and "/" in (t or "") for t, k in zip(raw_titles, keys))
        m_slash = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*", qty_free) if slash_heading else None
        match = m_plus or m_slash
        if match:
            row.setdefault("paid_quantity", match.group(1))
            row.setdefault("bonus_quantity", match.group(2))
        elif re.fullmatch(r"\s*\d+(?:\.\d+)?\s*", qty_free):
            row.setdefault("paid_quantity", qty_free.strip())
        else:
            warnings.append(f"Check combined Qty/Free cell '{qty_free}'.")


def _sample_values(grid, col_index: int, limit: int = 3) -> list[str]:
    seen: list[str] = []
    for row in grid.rows:
        if col_index >= len(row):
            continue
        val = (row[col_index] or "").strip()
        if val and val not in seen:
            seen.append(val)
            if len(seen) >= limit:
                break
    return seen


def _validate_sensitive_heading_values(grid, keys) -> None:
    """Be stricter on batch/expiry: maths cannot check them, so contradictive values clear the heading."""
    for i, key in enumerate(keys):
        vals = [(r[i] or "").strip() for r in grid.rows if i < len(r) and (r[i] or "").strip()]
        if not vals:
            continue
        if key == "batch_number" and all(_STRICT_MONTH_YEAR_RE.fullmatch(v) for v in vals):
            keys[i] = None
        elif key in ("expiry_date", "manufacturing_date") and not any(_DATE_LIKE_RE.search(v) for v in vals):
            keys[i] = None


def _math_matches_field(grid, keys, col_idx: int, target: str) -> bool:
    """Return True only when >= 2 rows independently satisfy exact Decimal math with 0 contradictions."""
    def unique_idx(name: str) -> int | None:
        return keys.index(name) if keys.count(name) == 1 else None

    qty_i = unique_idx("paid_quantity")
    inv_i = unique_idx("invoice_quantity")
    rate_i = unique_idx("billing_rate")
    gross_i = unique_idx("gross")
    disc_pct_i = unique_idx("discount_percent")
    disc_amt_i = unique_idx("discount_amount")
    tax_i = unique_idx("taxable_value")
    net_i = unique_idx("net_amount")
    cgst_r_i, sgst_r_i, igst_r_i = unique_idx("cgst_rate"), unique_idx("sgst_rate"), unique_idx("igst_rate")
    tax_amt_idxs = [keys.index(k) for k in ("cgst_amount", "sgst_amount", "igst_amount") if keys.count(k) == 1]
    name_i = unique_idx("item_name")

    def cell(row, idx):
        return to_decimal(row[idx]) if idx is not None and idx < len(row) else None

    support = 0
    checked = 0
    non_zero_seen = False
    for row in grid.rows:
        if name_i is not None and not (row[name_i] or "").strip():
            continue
        val = cell(row, col_idx)
        if val is None:
            continue
        q = cell(row, qty_i) if qty_i is not None else cell(row, inv_i)
        rate = cell(row, rate_i)
        gross = cell(row, gross_i)
        disc_amt = cell(row, disc_amt_i)
        disc_pct = cell(row, disc_pct_i)
        taxable = cell(row, tax_i)
        net = cell(row, net_i)
        taxes = [cell(row, idx) for idx in tax_amt_idxs if idx != col_idx]
        tax_sum = sum((t for t in taxes if t is not None), Decimal("0")) if taxes and None not in taxes else None

        ok: bool | None = None
        if target == "paid_quantity":
            if val <= 0:
                return False
            if rate is not None and rate > 0:
                if gross is not None:
                    ok = abs(val * rate - gross) <= _MONEY_TOL
                    if ok and val != 1 and rate != gross:
                        non_zero_seen = True
                elif taxable is not None:
                    d = disc_amt if disc_amt is not None else (val * rate * (disc_pct or Decimal("0")) / Decimal("100"))
                    ok = abs(val * rate - d - taxable) <= _MONEY_TOL
                    if ok and val != 1 and val != disc_pct:
                        non_zero_seen = True
        elif target == "billing_rate":
            if val <= 0:
                return False
            if q is not None and q > 0:
                if gross is not None:
                    ok = abs(q * val - gross) <= _MONEY_TOL
                    if ok and q > 1:
                        non_zero_seen = True
                elif taxable is not None and disc_amt is not None:
                    ok = abs(q * val - disc_amt - taxable) <= _MONEY_TOL
                    if ok and q > 1:
                        non_zero_seen = True
                elif taxable is not None and disc_pct is None and disc_amt is None:
                    ok = abs(q * val - taxable) <= _MONEY_TOL
                    if ok and q > 1:
                        non_zero_seen = True
        elif target == "gross":
            if val <= 0:
                return False
            if q is not None and rate is not None and q > 0 and rate > 0:
                ok = abs(q * rate - val) <= _MONEY_TOL
                if ok and q > 1 and (taxable is None or abs(val - taxable) > _MONEY_TOL):
                    non_zero_seen = True
        elif target == "discount_percent":
            if not (0 <= val <= 100):
                return False
            base = gross if gross is not None else (q * rate if q is not None and rate is not None else None)
            if base is not None and base > 0:
                if disc_amt is not None:
                    ok = abs(base * val / Decimal("100") - disc_amt) <= _MONEY_TOL
                elif taxable is not None:
                    ok = abs(base - base * val / Decimal("100") - taxable) <= _MONEY_TOL
                if ok and val > 0:
                    non_zero_seen = True
        elif target == "discount_amount":
            if val < 0:
                return False
            base = gross if gross is not None else (q * rate if q is not None and rate is not None else None)
            if base is not None and base > 0:
                if disc_pct is not None:
                    ok = abs(base * disc_pct / Decimal("100") - val) <= _MONEY_TOL
                elif taxable is not None:
                    ok = abs(base - val - taxable) <= _MONEY_TOL
                if ok and val > 0:
                    non_zero_seen = True
        elif target == "taxable_value":
            if val <= 0:
                return False
            if gross is not None and (disc_amt is not None or disc_pct is not None):
                d = disc_amt if disc_amt is not None else (gross * (disc_pct or Decimal("0")) / Decimal("100"))
                ok = abs(gross - d - val) <= _MONEY_TOL
                if ok and d > 0:
                    non_zero_seen = True
            elif net is not None and tax_sum is not None and tax_sum > 0:
                ok = abs(val + tax_sum - net) <= _MONEY_TOL
                if ok:
                    non_zero_seen = True
        elif target == "net_amount":
            if val <= 0:
                return False
            if taxable is not None and tax_sum is not None and tax_sum > 0:
                ok = abs(taxable + tax_sum - val) <= _MONEY_TOL
                if ok:
                    non_zero_seen = True
        elif target == "bonus_quantity":
            if val < 0:
                return False
            if inv_i is not None and qty_i is not None:
                inv_q = cell(row, inv_i)
                paid_q = cell(row, qty_i)
                if inv_q is not None and paid_q is not None:
                    ok = abs((inv_q - paid_q) - val) <= _QTY_TOL
                    if ok and val > 0:
                        non_zero_seen = True
        elif target in ("cgst_amount", "sgst_amount", "igst_amount"):
            rate_col = {"cgst_amount": cgst_r_i, "sgst_amount": sgst_r_i, "igst_amount": igst_r_i}[target]
            t_rate = cell(row, rate_col)
            if taxable is not None and t_rate is not None and t_rate > 0:
                ok = abs(taxable * t_rate / Decimal("100") - val) <= _MONEY_TOL
                if ok and val > 0:
                    non_zero_seen = True

        if ok is False:
            return False
        if ok is True:
            checked += 1
            support += 1

    # Require >= 2 independent corroborating rows and at least 1 non-trivial row.
    return checked >= 2 and support >= 2 and non_zero_seen


def _infer_numeric_columns_from_math(grid, keys) -> None:
    """Resolve unknown numeric columns strictly when ONE unique field fits across rows with 0 conflicts.

    Never infers batch_number, expiry_date, manufacturing_date, item_name, material_code, or hsn_code.
    """
    if len(grid.rows) < 2:
        return
    candidates = (
        "paid_quantity", "billing_rate", "gross", "discount_percent", "discount_amount",
        "taxable_value", "net_amount", "bonus_quantity", "cgst_amount", "sgst_amount", "igst_amount",
    )
    unresolved = [i for i, k in enumerate(keys) if k is None and any((r[i] or "").strip() for r in grid.rows)]
    if not unresolved:
        return
    col_matches: dict[int, list[str]] = {}
    for col_idx in unresolved:
        # Must be numeric in every non-blank row.
        vals = [(r[col_idx] or "").strip() for r in grid.rows if col_idx < len(r) and (r[col_idx] or "").strip()]
        if not vals or any(to_decimal(v) is None for v in vals):
            continue
        matched = [f for f in candidates if f not in keys and _math_matches_field(grid, keys, col_idx, f)]
        if matched:
            col_matches[col_idx] = matched
    field_counts = Counter(f for fs in col_matches.values() for f in fs)
    for col_idx, matched in col_matches.items():
        if len(matched) == 1 and field_counts[matched[0]] == 1:
            keys[col_idx] = matched[0]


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
        _split_combined_fields(row, grid.table_headers, keys, warnings)
        paid_val = row.get("paid_quantity")
        qty = paid_val or row.get("invoice_quantity")
        if paid_val and (not row.get("bonus_quantity") or to_decimal(row["bonus_quantity"]) == 0):
            row.setdefault("invoice_quantity", paid_val)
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
    # Only promote invoice_quantity -> paid_quantity for single-page grids with zero free/scheme cues
    # and verified line + header totals. Multi-page bills are checked once assembled.
    if grid.total_pages in (None, 1) and rows:
        row_dicts = [r.model_dump() for r in rows]
        if not has_free_or_scheme_cue(grid.table_headers, keys, row_dicts, grid.warnings):
            hdr_ok = _header_totals_agree(row_dicts, grid.header.model_dump())
            for item_obj, rdict in zip(rows, row_dicts):
                if can_promote_invoice_quantity(
                    rdict,
                    has_layout_headers=bool(grid.table_headers),
                    has_free_scheme=False,
                    printed_quantity_ok=None,
                    header_totals_ok=hdr_ok,
                ):
                    item_obj.paid_quantity = item_obj.invoice_quantity
    count = grid.printed_row_count
    if skipped and count == len(grid.rows):
        count -= skipped
    return SinglePageResponse(doc_type="totals" if skipped and not rows else grid.doc_type,
                              page_number=grid.page_number, total_pages=grid.total_pages, header=grid.header,
                              printed_row_count=count, items=rows, warnings=grid.warnings)


def layout_for(grid):
    from backend import db
    titles = grid.table_headers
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
    else:
        keys = map_header_titles(titles)
        _validate_sensitive_heading_values(grid, keys)
        _resolve_net_columns(grid, keys)
        for index, key in enumerate(keys):
            if key is None and not any((row[index] or "").strip() for row in grid.rows):
                keys[index] = "ignore"
        _infer_numeric_columns_from_math(grid, keys)
    samples = [_sample_values(grid, i) for i in range(len(titles))]
    return dict(
        fingerprint=layout_id,
        titles=titles,
        keys=keys,
        confirmed=bool(saved),
        sample=grid.rows[0] if grid.rows else [],
        samples=samples,
        unresolved=ambiguous(keys),
    )
