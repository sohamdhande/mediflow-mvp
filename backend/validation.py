from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.critical_fields import parse_date_preserve_raw, validate_gstin_checksum
from backend.dedup import flag_duplicate_items
from backend.grouping import detect_missing_pages, norm_invoice_no

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
MONEY_TOLERANCE = Decimal("0.02")
HEADER_AMOUNTS = ("taxable_total", "cgst_total", "sgst_total", "igst_total", "round_off", "invoice_total")
ROW_AMOUNTS = (
    "invoice_quantity", "paid_quantity", "bonus_quantity", "purchase_rate", "billing_rate",
    "ptr", "pts", "mrp", "discount_percent", "discount_amount", "taxable_value",
    "cgst_rate", "cgst_amount", "sgst_rate", "sgst_amount", "igst_rate", "igst_amount", "net_amount",
)
MONTH_YEAR = re.compile(
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[ ./-]?(?:20)?[0-9]{2}", re.I
)
NUMBER = re.compile(
    r"₹?\s*[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})"
    r"(?:\.[0-9]*)?|\.[0-9]+)\s*%?"
)


def to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip()
    if not NUMBER.fullmatch(text):
        return None
    cleaned = text.replace(",", "").replace("₹", "").replace("%", "").strip()
    try:
        d = Decimal(cleaned)
        return d if d.is_finite() and -30 <= d.adjusted() <= 30 else None
    except (InvalidOperation, ValueError):
        return None


def derive_line_taxes_exact(
    items: list[dict[str, Any]],
    header_tax_total: Any,
    *,
    base_key: str = "taxable_value",
) -> list[Decimal | None]:
    """
    Allocate an invoice-level GST total (e.g. CGST 334.89) proportionally across medicine rows
    using Python Decimal with exact penny reconciliation so the derived amounts sum EXACTLY
    to header_tax_total (never drifting by 1 paisa or copying the total into every row).
    """
    from decimal import ROUND_HALF_UP

    total_tax = to_decimal(header_tax_total)
    bases = [to_decimal(it.get(base_key)) if to_decimal(it.get(base_key)) is not None else to_decimal(it.get("net_amount")) for it in items]
    if total_tax is None or not items or any(b is None for b in bases):
        return [None] * len(items)
    base_sum = sum((b for b in bases if b is not None), Decimal("0"))
    if base_sum <= 0:
        return [None] * len(items)
    allocated: list[Decimal] = []
    running = Decimal("0")
    for idx, b in enumerate(bases):
        assert b is not None
        if idx == len(bases) - 1:
            amt = (total_tax - running).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            amt = (total_tax * b / base_sum).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            running += amt
        allocated.append(amt)
    return allocated


def _issue(
    *,
    code: str,
    severity: str,
    category: str,
    message: str,
    item_id: str | None = None,
    field: str | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "category": category,
        "field": field,
        "item_id": item_id,
        "message": message,
    }


def _invalid_numbers(record, fields, label, item_id=None):
    for field in fields:
        value = record.get(field)
        if value is None or not str(value).strip():
            continue
        number = to_decimal(value)
        percent = field in ("cgst_rate", "sgst_rate", "igst_rate", "discount_percent")
        if number is None or ("%" in str(value) and not percent) or (percent and not 0 <= number <= 100):
            yield _issue(code="INVALID_NUMBER", severity="error", category="financial",
                         item_id=item_id, field=field,
                         message=f"{label} has an invalid {field.replace('_', ' ')} ({value}). Check the printed digits.")


def validate_group(
    *,
    group: dict[str, Any],
    header: dict[str, Any],
    pages: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    items: list[dict[str, Any]],
    existing_invoice_match: str | None = None,
    export_mapping: dict[str, str] | None = None,
) -> tuple[str, list[dict[str, Any]], list[int]]:
    """
    Deterministic validation engine using Python Decimal for all financial math.
    Never modifies printed amounts or silently deletes duplicate items.

    Returns (status, issues, missing_pages).
    status is one of: 'verified', 'review', 'error', 'pending'.
    """
    issues: list[dict[str, Any]] = []

    if group.get("is_non_invoice"):
        return "verified", issues, []

    # --- Batch / completeness checks ---
    failed_batches = [b for b in batches if b.get("status") == "failed"]
    pending_batches = [b for b in batches if b.get("status") in ("pending", "running")]
    if failed_batches:
        for b in failed_batches:
            issues.append(
                _issue(
                    code="BATCH_FAILED",
                    severity="error",
                    category="completeness",
                    message=f"Extraction batch #{b['batch_index'] + 1} (pages {b.get('page_numbers')}) failed: {b.get('error_message') or 'unknown error'}. Retry this batch before exporting.",
                )
            )
    if pending_batches and not failed_batches:
        issues.append(
            _issue(
                code="BATCH_PENDING",
                severity="review",
                category="completeness",
                message=f"{len(pending_batches)} extraction batch(es) have not completed yet.",
            )
        )

    missing_pages = detect_missing_pages(pages, group.get("expected_total_pages"))
    if missing_pages:
        issues.append(
            _issue(
                code="MISSING_PAGES",
                severity="review",
                category="completeness",
                message=f"Missing invoice page(s): {', '.join(str(p) for p in missing_pages)}. Add the missing page(s) and rescan all pages of this bill together, or confirm to approve as a partial bill.",
            )
        )

    dup_uploads = [p for p in pages if p.get("is_duplicate_of")]
    for p in dup_uploads:
        issues.append(
            _issue(
                code="DUPLICATE_UPLOAD",
                severity="review",
                category="duplicate",
                message=f"Uploaded photo '{p.get('original_filename')}' is byte-identical to another uploaded photo. Verify it was not uploaded twice.",
            )
        )

    rows_by_photo: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item.get("source_photo_id"):
            rows_by_photo.setdefault(item["source_photo_id"], []).append(item)
    for page in pages:
        identity = page.get("identity") or {}
        if page.get("role") != "invoice_page" or page.get("is_duplicate_of"):
            continue
        layout = identity.get("layout") or {}
        if layout.get("unresolved"):
            titles = ", ".join(layout["titles"][i] or f"Column {i+1}" for i in layout["unresolved"])
            issues.append(_issue(code="UNMAPPED_COLUMNS", severity="error", category="completeness",
                                 message=f"Page {page.get('page_order')} needs a column mapping for {titles}."))
        page_rows = rows_by_photo.get(page["id"], [])
        expected = identity.get("printed_row_count")
        if not pending_batches and not failed_batches:
            found = len(page_rows)
            if expected is not None and found != expected:
                issues.append(_issue(code="ROW_COUNT_MISMATCH", severity="review", category="completeness",
                                     message=f"Page {page.get('page_order')} has {found} rows but the initial count was {expected}. Check the printed serials."))
            numbers = [row["row_number"] for row in page_rows if row.get("row_number") is not None]
            if any(b != a + 1 for a, b in zip(numbers, numbers[1:])):
                issues.append(_issue(code="ROW_SEQUENCE", severity="review", category="completeness",
                                     message=f"Page {page.get('page_order')} has a gap, repeat or change of order in the serial numbers. Check rows {', '.join(map(str, numbers))}."))
        for warning in identity.get("warnings") or []:
            issues.append(_issue(code="PAGE_WARNING", severity="review", category="invoice",
                                 message=f"Page {page.get('page_order')}: {warning}"))
        if (not failed_batches and not pending_batches and identity.get("has_medicine_rows")
                and not page_rows and not expected):
            issues.append(_issue(code="PAGE_WITHOUT_ROWS", severity="review", category="completeness",
                                 message=f"Page {page.get('page_order')} appeared to contain medicine rows but none were extracted."))

    from backend.einvoice_qr import discrepancies
    complete = not (missing_pages or pending_batches or failed_batches)
    if complete and items:
        expected_qty = {to_decimal((p.get("identity") or {}).get("printed_quantity")) for p in pages
                        if p.get("role") == "invoice_page" and not p.get("is_duplicate_of")} - {None}
        quantities = [to_decimal(r.get("paid_quantity") or r.get("invoice_quantity")) for r in items]
        if (len(expected_qty) == 1 and None not in quantities and sum(quantities) not in expected_qty
                and not any(to_decimal(r.get("bonus_quantity")) for r in items)):
            issues.append(_issue(code="TOTAL_QUANTITY_MISMATCH", severity="review", category="quantity",
                                 message=f"Items add up to {sum(quantities)} units. OCR read a printed total of "
                                         f"{next(iter(expected_qty))}. Check quantities against the photo."))
    for field, message in discrepancies(header, pages, items, complete):
        issues.append(_issue(code="QR_HEADER_MISMATCH" if field else "QR_ITEM_COUNT_MISMATCH",
                             severity="review", category="invoice", field=field, message=message))
    issues.extend(_invalid_numbers(header, HEADER_AMOUNTS, "Invoice"))
    if items and not missing_pages and not pending_batches and not failed_batches and not header.get("invoice_total"):
        priced = any(to_decimal(it.get(key)) is not None for it in items
                     for key in ("net_amount", "billing_rate", "taxable_value", "mrp", "ptr"))
        issues.append(_issue(code="MISSING_PAYABLE" if priced else "MISSING_INVOICE_TOTAL",
                             severity="review", category="financial",
                             field="invoice_total", message="No readable invoice total. Verify the final page and totals."))

    # --- Invoice identity checks ---
    if not (header.get("supplier_name") or "").strip():
        issues.append(_issue(code="MISSING_SUPPLIER", severity="error", category="invoice", field="supplier_name", message="Supplier name is missing."))

    sup_gstin = (header.get("supplier_gstin") or "").strip()
    if not sup_gstin:
        issues.append(_issue(code="MISSING_SUPPLIER_GSTIN", severity="review", category="invoice", field="supplier_gstin", message="Supplier GSTIN was not detected."))
    else:
        ok, err_msg = validate_gstin_checksum(sup_gstin)
        if not ok:
            issues.append(_issue(code="INVALID_SUPPLIER_GSTIN", severity="error", category="invoice", field="supplier_gstin", message=f"Supplier GSTIN '{header.get('supplier_gstin')}' is invalid: {err_msg}"))

    buy_gstin = (header.get("buyer_gstin") or "").strip()
    if buy_gstin:
        ok, err_msg = validate_gstin_checksum(buy_gstin)
        if not ok:
            issues.append(_issue(code="INVALID_BUYER_GSTIN", severity="error", category="invoice", field="buyer_gstin", message=f"Buyer GSTIN '{header.get('buyer_gstin')}' is invalid: {err_msg}"))

    inv_no = norm_invoice_no(header.get("invoice_number"))
    if not inv_no:
        issues.append(_issue(code="MISSING_INVOICE_NUMBER", severity="error", category="invoice", field="invoice_number", message="Invoice number is missing. Confirm invoice identity before exporting."))

    if not (header.get("invoice_date") or "").strip():
        issues.append(_issue(code="MISSING_INVOICE_DATE", severity="review", category="invoice", field="invoice_date", message="Invoice date is missing."))

    for field in ("invoice_date", "due_date"):
        parsed = parse_date_preserve_raw(header.get(field))
        if parsed["ambiguous"]:
            issues.append(_issue(code="CHECK_INVOICE_DATE", severity="review", category="invoice", field=field,
                                 message=f"Check {field.replace('_', ' ')}. {parsed['ambiguous']}"))

    if not (header.get("buyer_name") or "").strip():
        issues.append(_issue(code="MISSING_BUYER", severity="review", category="invoice", field="buyer_name", message="Buyer / customer name is missing."))

    if existing_invoice_match:
        issues.append(
            _issue(
                code="DUPLICATE_INVOICE_IN_HISTORY",
                severity="review",
                category="duplicate",
                field="invoice_number",
                message=(
                    f"Same supplier GSTIN and invoice number already exist in scan history (group {existing_invoice_match}). "
                    "If this is an intentional rescan, remove the older scan in History before approving; otherwise cancel this duplicate."
                ),
            )
        )

    grouping_conf = group.get("grouping_confidence")
    if grouping_conf is not None and float(grouping_conf) < 0.75:
        issues.append(
            _issue(
                code="UNCERTAIN_GROUPING",
                severity="review",
                category="invoice",
                message=group.get("grouping_reason") or "Invoice page grouping confidence is low; confirm all pages belong to this invoice.",
            )
        )

    # --- Duplicate row flagging (never deletes!) ---
    dup_pairs = flag_duplicate_items(items)
    item_by_id = {it["id"]: it for it in items}
    for dup_id, orig_id in dup_pairs:
        dup_item = item_by_id[dup_id]
        orig_item = item_by_id.get(orig_id, {})
        issues.append(
            _issue(
                code="POSSIBLE_DUPLICATE_ROW",
                severity="review",
                category="duplicate",
                item_id=dup_id,
                message=(
                    f"Possible repeated row: '{dup_item.get('item_name') or 'unnamed'}' "
                    f"(batch {dup_item.get('batch_number') or '—'}, page {dup_item.get('source_page') or '?'}) "
                    f"matches an earlier row (page {orig_item.get('source_page') or '?'}). Both rows were retained."
                ),
            )
        )

    # --- Medicine item checks + Decimal financial reconciliation ---
    if not items and not pending_batches and not failed_batches:
        issues.append(
            _issue(
                code="NO_MEDICINE_ITEMS",
                severity="error",
                category="medicine",
                message="No medicine rows were extracted for this invoice.",
            )
        )

    sum_net = Decimal("0")
    sum_net_count = 0
    sum_taxable = Decimal("0")
    sum_cgst = Decimal("0")
    sum_sgst = Decimal("0")
    sum_igst = Decimal("0")

    for idx, item in enumerate(items, start=1):
        label = item.get("item_name") or f"Row {idx}"
        item_issues: list[dict[str, Any]] = []
        conf = item.get("confidence") or {}

        for req_field, readable in (
            ("item_name", "medicine name"),
            ("batch_number", "batch number"),
            ("expiry_date", "expiry date"),
        ):
            if not (item.get(req_field) or "").strip():
                item_issues.append(
                    _issue(
                        code=f"MISSING_{req_field.upper()}",
                        severity="review",
                        category="medicine",
                        item_id=item["id"],
                        field=req_field,
                        message=f"{label}: {readable} is missing.",
                    )
                )

        missing_export_qty = False
        for column, source in (export_mapping or {}).items():
            if source not in ("item.paid_quantity", "item.invoice_quantity"):
                continue
            field = source.split(".")[1]
            if not str(item.get(field) or "").strip():
                missing_export_qty = True
                item_issues.append(_issue(
                    code="EMPTY_EXPORT_QUANTITY", severity="error", category="quantity",
                    item_id=item["id"], field=field,
                    message=f"{label} would export a blank {column}. Verify the {field.replace('_', ' ')} or change the template mapping.",
                ))

        if not missing_export_qty and not (item.get("paid_quantity") or item.get("invoice_quantity") or "").strip():
            item_issues.append(
                _issue(
                    code="MISSING_QUANTITY",
                    severity="review",
                    category="quantity",
                    item_id=item["id"],
                    field="paid_quantity",
                    message=f"{label}: quantity is missing.",
                )
            )
        if not (str(item.get("ptr") or "").strip()) and (str(item.get("mrp") or "").strip() or str(item.get("billing_rate") or "").strip()):
            item_issues.append(
                _issue(
                    code="MISSING_PTR",
                    severity="review",
                    category="financial",
                    item_id=item["id"],
                    field="ptr",
                    message=f"{label}: PTR (Price T.P.) is missing. Verify against the printed invoice before approving.",
                )
            )

        item_issues.extend(_invalid_numbers(item, ROW_AMOUNTS, label, item["id"]))
        batch = (item.get("batch_number") or "").strip()
        expiry = (item.get("expiry_date") or "").strip()
        mat_code = (item.get("material_code") or "").strip()
        hsn_code = (item.get("hsn_code") or "").strip()
        mfr_name = (item.get("manufacturer_name") or "").strip()
        if mat_code and hsn_code and mat_code == hsn_code:
            item_issues.append(_issue(
                code="ITEM_CODE_IS_HSN", severity="error", category="medicine",
                field="material_code", item_id=item["id"],
                message=f"{label}: item code '{mat_code}' matches HSN code. Extract the printed product/FG code or leave blank.",
            ))
        elif not mat_code and len(items) >= 2 and sum(1 for it in items if (it.get("material_code") or "").strip()) * 2 >= len(items):
            item_issues.append(_issue(
                code="MISSING_ITEM_CODE", severity="review", category="medicine",
                field="material_code", item_id=item["id"],
                message=f"{label}: product code is blank while other rows on this invoice have one. Verify from the photograph.",
            ))
        if mfr_name and batch and mfr_name.casefold() == batch.casefold():
            item_issues.append(_issue(
                code="MANUFACTURER_LOOKS_LIKE_BATCH", severity="review", category="medicine",
                field="manufacturer_name", item_id=item["id"],
                message=f"{label}: manufacturer '{mfr_name}' matches batch number. Check shifted columns.",
            ))
        if batch and (MONTH_YEAR.fullmatch(batch) or batch.casefold() == expiry.casefold()):
            item_issues.append(_issue(code="BATCH_LOOKS_LIKE_DATE", severity="review", category="medicine",
                                      field="batch_number", item_id=item["id"],
                                      message=f"{label} has a date-like batch ({batch}). Verify the batch and expiry columns."))
        if expiry and re.fullmatch(r"\d{1,2}[./-]\d{2,4}\s+\d{1,2}[./-]\d{2,4}", expiry):
            item_issues.append(_issue(code="MERGED_DATES", severity="error", category="medicine",
                                      field="expiry_date", item_id=item["id"],
                                      message=f"{label} has two expiry dates. Check manufacture and expiry separately."))
        elif expiry and not re.search(r"[0-9]{2}", expiry):
            item_issues.append(_issue(code="UNREADABLE_EXPIRY", severity="review", category="medicine",
                                      field="expiry_date", item_id=item["id"],
                                      message=f"{label} has an unreadable expiry ({expiry}). Check the printed date."))

        if expiry and item.get("manufacturing_date"):
            made = parse_date_preserve_raw(item["manufacturing_date"])["normalized"]
            expires = parse_date_preserve_raw(expiry)["normalized"]
            if made and expires and made[:7] > expires[:7]:
                item_issues.append(_issue(
                    code="EXPIRY_BEFORE_MANUFACTURE", severity="error", category="medicine",
                    field="expiry_date", item_id=item["id"],
                    message=f"{label} expires before manufacture. Check both printed dates.",
                ))

        # Quantity reconciliation when all three are present.
        inv_qty = to_decimal(item.get("invoice_quantity"))
        paid_qty = to_decimal(item.get("paid_quantity"))
        bonus_qty = to_decimal(item.get("bonus_quantity"))
        disc_pct = to_decimal(item.get("discount_percent"))
        effective_qty = paid_qty if paid_qty is not None else inv_qty
        # A sale quantity may legitimately equal a percentage. Require independent
        # arithmetic evidence. PTR is a trade price, not necessarily the billed rate.
        rate = to_decimal(item.get("billing_rate"))
        ptr, ceiling = to_decimal(item.get("ptr")), to_decimal(item.get("mrp"))
        if (rate and rate > 0 and effective_qty and effective_qty > 1 and ptr == rate * effective_qty
                and ceiling and 0 < ceiling < ptr):
            item_issues.append(_issue(
                code="PTR_IS_LINE_TOTAL", severity="error", category="financial",
                field="ptr", item_id=item["id"],
                message=f"{label} · PTR {ptr} exceeds MRP and equals the full line value. Enter the printed unit price.",
            ))
        discount = to_decimal(item.get("discount_amount"))
        net = to_decimal(item.get("net_amount"))
        if rate is not None and rate > 0 and effective_qty is not None and effective_qty > 0 and (
            disc_pct is not None or discount is not None
        ):
            gross = rate * effective_qty
            expected_discount = gross * disc_pct / 100 if disc_pct is not None else discount
            expected = gross - expected_discount
            tax = sum((to_decimal(item.get(t + "_amount")) or Decimal(0)) for t in ("cgst", "sgst", "igst"))
            rate_tax = sum((to_decimal(item.get(t + "_rate")) or Decimal(0)) for t in ("cgst", "sgst", "igst"))
            possible = (expected, expected + tax, expected * (1 + rate_tax / 100))
            wrong_discount = discount is not None and abs(discount - expected_discount) > MONEY_TOLERANCE
            wrong_net = net is not None and all(abs(net - v) > MONEY_TOLERANCE for v in possible)
            if wrong_discount or wrong_net:
                copied = effective_qty == disc_pct
                field = ("paid_quantity" if paid_qty is not None else "invoice_quantity") if copied else (
                    "discount_amount" if wrong_discount else "net_amount")
                hint = "Quantity matches the discount percentage. Check SALE QTY." if copied else (
                    "Check discount and net value on the same printed row.")
                item_issues.append(_issue(
                    code="QTY_IS_DISCOUNT_PERCENT" if copied else "DISCOUNT_ROW_MISMATCH",
                    severity="error", category="quantity" if copied else "financial",
                    item_id=item["id"], field=field,
                    message=f"{label} · {hint} {effective_qty} × {rate} less {expected_discount:.2f} gives {expected:.2f} before tax.",
                ))
        if (net is not None and effective_qty is not None and effective_qty > 0
                and (mrp := to_decimal(item.get("mrp"))) is not None and mrp > 0
                and net > mrp * effective_qty + MONEY_TOLERANCE and not any(
                    i["code"] in ("QTY_IS_DISCOUNT_PERCENT", "DISCOUNT_ROW_MISMATCH") for i in item_issues)):
            item_issues.append(_issue(code="NET_EXCEEDS_MRP", severity="error", category="financial",
                                      field="net_amount", item_id=item["id"],
                                      message=f"{label} · Net amount {net} exceeds {effective_qty} × MRP {mrp}. Check row alignment."))
        if net is None and item.get("net_amount") in (None, "") and "item.net_amount" in (export_mapping or {}).values() and (
            rate is not None or item.get("taxable_value")
        ):
            item_issues.append(_issue(code="MISSING_LINE_NET", severity="error", category="financial",
                                      item_id=item["id"], field="net_amount", message=f"{label} would export a blank net amount."))
        if inv_qty is not None and paid_qty is not None and bonus_qty is not None:
            if abs((paid_qty + bonus_qty) - inv_qty) > Decimal("0.001"):
                item_issues.append(
                    _issue(
                        code="QUANTITY_MISMATCH",
                        severity="review",
                        category="quantity",
                        item_id=item["id"],
                        field="invoice_quantity",
                        message=f"{label}: paid ({paid_qty}) + bonus ({bonus_qty}) != printed invoice qty ({inv_qty}).",
                    )
                )

        # Low-confidence field checks.
        low_fields = [k for k, v in conf.items() if isinstance(v, (int, float)) and v < 0.75]
        if low_fields:
            item_issues.append(
                _issue(
                    code="LOW_CONFIDENCE",
                    severity="review",
                    category="medicine",
                    item_id=item["id"],
                    message=f"{label}: low extraction confidence on {', '.join(low_fields)}.",
                )
            )

        # Model-emitted warnings.
        for w in item.get("warnings") or []:
            if isinstance(w, str) and w.strip():
                item_issues.append(
                    _issue(
                        code="EXTRACTION_WARNING",
                        severity="review",
                        category="medicine",
                        item_id=item["id"],
                        message=f"{label}: {w.strip()}",
                    )
                )

        # Decimal financial checks (per item).
        taxable = to_decimal(item.get("taxable_value"))
        cgst_amt = to_decimal(item.get("cgst_amount")) or Decimal("0")
        sgst_amt = to_decimal(item.get("sgst_amount")) or Decimal("0")
        igst_amt = to_decimal(item.get("igst_amount")) or Decimal("0")
        net_amt = to_decimal(item.get("net_amount"))
        both_gst = (cgst_amt > 0 or sgst_amt > 0) and igst_amt > 0
        if both_gst:
            item_issues.append(_issue(
                code="BOTH_INTRA_AND_INTER_TAX",
                severity="error",
                category="financial",
                item_id=item["id"],
                field="igst_amount",
                message=f"{label} has both CGST/SGST ({cgst_amt + sgst_amt:.2f}) and IGST ({igst_amt:.2f}). A GST line cannot use both intra-state and inter-state tax.",
            ))

        # Many Indian pharma invoices calculate GST on net_amount or (taxable - discount)
        # while an extraction may capture gross pre-discount value in taxable_value.
        tax_base = taxable
        if taxable is not None and not both_gst:
            if net_amt is not None and abs(taxable - net_amt) > MONEY_TOLERANCE:
                sample_matches_net = any(
                    (r := to_decimal(item.get(f"{t}_rate"))) is not None
                    and (a := to_decimal(item.get(f"{t}_amount"))) is not None
                    and abs((net_amt * r / 100) - a) <= MONEY_TOLERANCE
                    and abs((taxable * r / 100) - a) > MONEY_TOLERANCE
                    for t in ("cgst", "sgst", "igst")
                )
                if sample_matches_net:
                    tax_base = net_amt

            if tax_base == taxable and discount is not None and discount > 0:
                discounted_base = taxable - discount
                tax_sum = cgst_amt + sgst_amt + igst_amt
                rate_matches_disc = any(
                    (r := to_decimal(item.get(f"{t}_rate"))) is not None
                    and (a := to_decimal(item.get(f"{t}_amount"))) is not None
                    and abs((discounted_base * r / 100) - a) <= MONEY_TOLERANCE
                    and abs((taxable * r / 100) - a) > MONEY_TOLERANCE
                    for t in ("cgst", "sgst", "igst")
                )
                net_matches_disc = net_amt is not None and (
                    (abs(discounted_base - net_amt) <= MONEY_TOLERANCE and abs(taxable - net_amt) > MONEY_TOLERANCE)
                    or (tax_sum > 0 and abs(discounted_base + tax_sum - net_amt) <= MONEY_TOLERANCE
                        and abs(taxable + tax_sum - net_amt) > MONEY_TOLERANCE)
                )
                if rate_matches_disc or net_matches_disc:
                    tax_base = discounted_base

        if taxable is not None and discount is not None and net_amt is not None and abs(taxable - discount - net_amt) <= MONEY_TOLERANCE:
            tax_base = net_amt
        if tax_base is not None:
            for tax in ("cgst", "sgst", "igst"):
                rate = to_decimal(item.get(f"{tax}_rate"))
                amount = to_decimal(item.get(f"{tax}_amount"))
                if rate is None or amount is None:
                    continue
                expected = tax_base * rate / 100
                if abs(expected - amount) > MONEY_TOLERANCE:
                    item_issues.append(_issue(
                        code="TAX_RATE_MISMATCH", severity="review", category="financial",
                        field=f"{tax}_amount", item_id=item["id"],
                        message=f"{label} shows {tax.upper()} of {amount} but {rate}% of {tax_base} is {expected:.2f}.",
                    ))

        if net_amt is not None:
            sum_net += net_amt
            sum_net_count += 1
        if tax_base is not None:
            sum_taxable += tax_base
        sum_cgst += cgst_amt
        sum_sgst += sgst_amt
        sum_igst += igst_amt

        if not both_gst and tax_base is not None and net_amt is not None and any(
            to_decimal(item.get(field)) is not None for field in ("cgst_amount", "sgst_amount", "igst_amount")
        ):
            expected_net = tax_base + cgst_amt + sgst_amt + igst_amt
            # Some Indian pharma invoices (e.g. Mankind) print pre-tax taxable value in the "Net Amount" column.
            matches_post_tax = abs(expected_net - net_amt) <= MONEY_TOLERANCE
            matches_pre_tax = abs(tax_base - net_amt) <= MONEY_TOLERANCE
            if not matches_post_tax and not matches_pre_tax:
                item_issues.append(
                    _issue(
                        code="ITEM_TAX_SUM_MISMATCH",
                        severity="review",
                        category="financial",
                        item_id=item["id"],
                        field="net_amount",
                        message=f"{label}: taxable ({tax_base}) + GST ({cgst_amt + sgst_amt + igst_amt}) = {expected_net:.2f}, printed net is {net_amt:.2f}.",
                    )
                )

        # Set row status.
        if any(i["severity"] == "error" for i in item_issues):
            item["row_status"] = "error"
        elif item_issues or item.get("is_duplicate_flag"):
            item["row_status"] = "review"
        else:
            item["row_status"] = "verified"

        issues.extend(item_issues)

    # --- Column-shift & subtotal-as-row detection (catches Macleods-style shifted net amounts) ---
    taxable_header = to_decimal(header.get("taxable_total"))
    if len(items) >= 2:
        row_nets = [to_decimal(it.get("net_amount")) for it in items]
        last_net = row_nets[-1]
        if (last_net is not None and last_net > 0 and taxable_header is not None
                and any(n is not None and n > 0 for n in row_nets[:-1])
                and abs(last_net - taxable_header) <= MONEY_TOLERANCE):
            issues.append(_issue(
                code="SUBTOTAL_IN_MEDICINE_ROW", severity="error", category="financial",
                item_id=items[-1]["id"], field="net_amount",
                message=f"{items[-1].get('item_name') or 'Last row'} net amount ({last_net:.2f}) matches the page/invoice subtotal ({taxable_header:.2f}). Table amounts appear shifted.",
            ))
        # Restrict comparisons to neighbouring rows on the same page.
        def expected_net(it):
            qty = to_decimal(it.get("paid_quantity"))
            if qty is None:
                qty = to_decimal(it.get("invoice_quantity"))
            rate = to_decimal(it.get("billing_rate"))
            if qty is None or rate is None:
                return None
            discount = to_decimal(it.get("discount_amount"))
            if discount is None:
                discount = qty * rate * (to_decimal(it.get("discount_percent")) or Decimal(0)) / 100
            return qty * rate - discount

        expected_rows = list(map(expected_net, items))
        for direction in (-1, 1):
            shifted = []
            for i, net in enumerate(row_nets):
                j = i + direction
                if not 0 <= j < len(items) or items[i].get("source_page") != items[j].get("source_page"):
                    continue
                if (net is not None and expected_rows[j] is not None and expected_rows[i] is not None
                        and abs(net - expected_rows[j]) <= MONEY_TOLERANCE
                        and abs(net - expected_rows[i]) > MONEY_TOLERANCE):
                    shifted.append(items[i])
            if len(shifted) >= 2:
                for row in shifted:
                    row["row_status"] = "error"
                issues.append(_issue(code="SHIFTED_ROW_AMOUNTS", severity="error", category="financial",
                                     field="net_amount", item_id=shifted[0]["id"],
                                     message=f"{len(shifted)} net amounts match adjacent rows. Check the printed row alignment."))

    # --- Supplier-agnostic price ratio outlier check (e.g. catches 199.10 vs 190.10 when S.P./T.P. is 0.90) ---
    if len(items) >= 3:
        ratios: list[tuple[dict[str, Any], Decimal, Decimal, Decimal]] = []
        for it in items:
            sp = to_decimal(it.get("billing_rate"))
            tp = to_decimal(it.get("ptr"))
            if sp is not None and tp is not None and tp > 0 and sp > 0:
                ratios.append((it, sp / tp, sp, tp))
        if len(ratios) >= 3:
            sorted_r = sorted(r[1] for r in ratios)
            median_r = sorted_r[len(sorted_r) // 2]
            consistent_count = sum(1 for _, r, _, _ in ratios if abs(r - median_r) <= Decimal("0.01"))
            if consistent_count >= max(3, len(ratios) - 1):
                for it, r, sp, tp in ratios:
                    if abs(r - median_r) > Decimal("0.02"):
                        it["row_status"] = "review"
                        issues.append(_issue(
                            code="PRICE_RATIO_OUTLIER", severity="review", category="financial",
                            item_id=it["id"], field="ptr",
                            message=(
                                f"{it.get('item_name') or 'Row'}: billing rate ({sp:.2f}) / PTR ({tp:.2f}) = {r:.3f}, "
                                f"whereas other rows consistently use ~{median_r:.3f}. Check printed digit (e.g. 0 vs 9)."
                            ),
                        ))

    # --- Header totals reconciliation ---
    for field, total in (("taxable", sum_taxable), ("cgst", sum_cgst), ("sgst", sum_sgst), ("igst", sum_igst)):
        key = f"{field}_total"
        amount = to_decimal(header.get(key))
        item_key = "taxable_value" if field == "taxable" else f"{field}_amount"
        if amount is not None and items and all(to_decimal(row.get(item_key)) is not None for row in items):
            matches = abs(amount - total) <= MONEY_TOLERANCE
            if not matches:
                issues.append(_issue(code=f"{field.upper()}_TOTAL_MISMATCH", severity="review",
                                     category="financial", field=key,
                                     message=f"{field.upper()} rows add up to {total:.2f}, printed total is {amount:.2f}."))
    inv_total = to_decimal(header.get("invoice_total"))
    round_off = to_decimal(header.get("round_off")) or Decimal("0")
    cgst_hdr = to_decimal(header.get("cgst_total")) or Decimal("0")
    sgst_hdr = to_decimal(header.get("sgst_total")) or Decimal("0")
    igst_hdr = to_decimal(header.get("igst_total")) or Decimal("0")
    if (cgst_hdr > 0 or sgst_hdr > 0) and igst_hdr > 0:
        issues.append(_issue(
            code="BOTH_INTRA_AND_INTER_TAX",
            severity="error",
            category="financial",
            field="igst_total",
            message=f"Invoice header has both CGST/SGST ({cgst_hdr + sgst_hdr:.2f}) and IGST ({igst_hdr:.2f}). A GST invoice cannot use both intra-state and inter-state tax.",
        ))
    if abs(round_off) > 1 and round_off in (cgst_hdr, sgst_hdr, igst_hdr):
        issues.append(_issue(code="INVALID_ROUND_OFF", severity="error", category="financial", field="round_off",
                             message="Round off duplicates a tax total. Check the printed adjustment."))
    if inv_total is not None and items and sum_net_count != len(items):
        issues.append(_issue(code="INCOMPLETE_NET_TOTAL", severity="review", category="financial",
                             field="invoice_total",
                             message=f"Only {sum_net_count} of {len(items)} rows have readable net amounts. Check totals manually."))
    if inv_total is not None and sum_net_count == len(items) and sum_net_count > 0:
        expected_inclusive = sum_net + round_off
        expected_plus_footer_tax = sum_net + cgst_hdr + sgst_hdr + igst_hdr + round_off
        tolerance = MONEY_TOLERANCE if header.get("round_off") else Decimal("0.50")
        matches_inclusive = abs(expected_inclusive - inv_total) <= tolerance
        matches_plus_tax = abs(expected_plus_footer_tax - inv_total) <= tolerance
        # When a printed taxable base and GST agree with the rows, accepting
        # both conventions would allow GST to be omitted or counted twice.
        footer_tax = cgst_hdr + sgst_hdr + igst_hdr
        if taxable_header is not None and footer_tax > tolerance:
            if abs(sum_net - taxable_header) <= MONEY_TOLERANCE:
                matches_inclusive = False
            elif abs(sum_net - taxable_header - footer_tax) <= MONEY_TOLERANCE:
                matches_plus_tax = False
        if not matches_inclusive and not matches_plus_tax:
            issues.append(
                _issue(
                    code="INVOICE_TOTAL_MISMATCH",
                    severity="review",
                    category="financial",
                    field="invoice_total",
                    message=f"Invoice total {inv_total:.2f} does not reconcile with row net {sum_net:.2f}, GST {footer_tax:.2f} and round off {round_off:.2f}. Check the final page.",
                )
            )

    # Include findings made after the row loop and never downgrade a row error.
    for issue in issues:
        if issue.get("item_id") and issue["severity"] == "error":
            item_by_id[issue["item_id"]]["row_status"] = "error"

    if pending_batches and not failed_batches:
        status = "pending"
    elif any(i["severity"] == "error" for i in issues):
        status = "error"
    elif issues:
        status = "review"
    else:
        status = "verified"

    return status, issues, missing_pages

