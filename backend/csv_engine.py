from __future__ import annotations

import csv
import io
import re
from contextlib import nullcontext
from decimal import Decimal
from datetime import datetime
from zipfile import BadZipFile, ZipFile
from typing import Any

from backend import config, db


def parse_template_file(filename: str, raw: bytes) -> tuple[list[str], list[str]]:
    """
    Parse a CSV or Excel (.xlsx) template file.
    Returns (headers, first_populated_sample_row).
    Preserves exact header names (including spelling/casing) and column order.
    """
    def sample(rows):
        headers = []
        values = []
        missing = set()
        for row in rows:
            if not headers:
                headers = ["" if cell is None else str(cell).strip("\ufeff\r\n") for cell in row]
                if not any(h.strip() for h in headers):
                    headers = []
                    continue
                if len(headers) < 2:
                    raise ValueError("Template must have at least two columns.")
                seen_headers: set[str] = set()
                for h in headers:
                    label = h.strip()
                    if label in seen_headers:
                        raise ValueError(f"Template contains duplicate column header: '{label}'.")
                    if label:
                        seen_headers.add(label)
                values = [""] * len(headers)
                missing = set(range(len(headers)))
                continue
            for index in tuple(missing):
                if index < len(row) and row[index] is not None and str(row[index]).strip():
                    values[index] = str(row[index])
                    missing.remove(index)
            if not missing:
                break
        if not headers:
            raise ValueError("Template has no headers.")
        return headers, values

    if filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        from xml.etree.ElementTree import ParseError

        try:
            with ZipFile(io.BytesIO(raw)) as archive:
                if sum(part.file_size for part in archive.infolist()) > 64 * 1024 * 1024:
                    raise ValueError("Expanded workbook exceeds 64 MB.")
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            try:
                if wb.active is None:
                    raise ValueError("Workbook has no active sheet.")
                return sample(wb.active.iter_rows(values_only=True))
            finally:
                wb.close()
        except (BadZipFile, KeyError, OSError, ParseError, IndexError, TypeError) as exc:
            raise ValueError("Invalid Excel workbook.") from exc

    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return sample(csv.reader(io.StringIO(raw.decode(encoding))))
        except UnicodeDecodeError:
            continue
        except csv.Error as exc:
            raise ValueError("Invalid CSV file.") from exc
    raise ValueError("Unable to decode CSV file. Save it as UTF-8.")


def _format_like_sample(value: Any, sample: str) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    # Always strip thousands separators from plain numeric amounts (e.g. "1,245.79" -> "1245.79").
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{2,3})+\.\d+", text) or re.fullmatch(r"[+-]?\d{1,3}(?:,\d{2,3})+", text):
        text = text.replace(",", "")
    sample_text = (sample or "").strip().replace(",", "")
    if not sample_text:
        return text
    num_re = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")
    if not num_re.match(sample_text) or not num_re.match(text):
        return text
    # Leading-zero integer width preservation (e.g. "000010" or "00123")
    if "." not in sample_text and re.match(r"^0\d+$", sample_text):
        return text.zfill(len(sample_text)) if text.isdigit() else text
    # Decimal precision preservation (e.g. "12.50" -> 2 decimals)
    if "." in sample_text:
        decimals = len(sample_text.split(".")[1])
        try:
            return f"{Decimal(text):.{decimals}f}"
        except Exception:
            return text
    return text


def _get_field_value(source: str, header: dict[str, Any], item: dict[str, Any], supplier_code_map: dict[str, str]) -> Any:
    if not source or source == "blank":
        return ""
    # Never copy a large invoice-level tax total (> ₹1) into round_off.
    if source == "header.round_off" and item and header.get("round_off"):
        ro = str(header.get("round_off") or "").strip().replace(",", "")
        try:
            ro_large = abs(Decimal(ro)) > Decimal("1")
        except Exception:
            ro_large = False
        if ro_large:
            for tax_key in ("cgst_total", "sgst_total", "igst_total"):
                tk = str(header.get(tax_key) or "").strip().replace(",", "")
                if tk and ro == tk:
                    return ""
    if source.startswith("header."):
        key = source.split(".", 1)[1]
        # Always export authoritative raw identifier (preserving '/', '-', leading zeros).
        if key == "invoice_number":
            return header.get("invoice_number_raw") or header.get("invoice_number") or ""
        if key == "supplier_gstin":
            return header.get("supplier_gstin_raw") or header.get("supplier_gstin") or ""
        if key == "buyer_gstin":
            return header.get("buyer_gstin_raw") or header.get("buyer_gstin") or ""
        return header.get(key) or ""
    if source.startswith("item."):
        key = source.split(".", 1)[1]
        val = item.get(key)
        # Optionally resolve internal material code from supplier profile map ONLY when printed code is empty.
        if key == "material_code" and not val and item.get("item_name"):
            norm_name = item["item_name"].strip().lower()
            mapped = supplier_code_map.get(norm_name)
            if mapped:
                return mapped
        return "" if val is None else val
    return ""


XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _date_for_export(value, fmt):
    if not fmt or not value:
        return value
    formats = {"DD/MM/YYYY": "%d/%m/%Y", "DD-MM-YYYY": "%d-%m-%Y", "YYYY-MM-DD": "%Y-%m-%d",
               "DD.MM.YYYY": "%d.%m.%Y", "YYYY/MM/DD": "%Y/%m/%d"}
    target = formats.get(fmt.strip().upper())
    if target:
        for pattern in formats.values():
            try:
                return datetime.strptime(str(value), pattern).strftime(target)
            except ValueError:
                continue
    return value


def spreadsheet_cell(value):
    text = str(value) if value is not None else ""
    if text.lstrip().startswith(("=", "+", "-", "@")) and not re.fullmatch(r"[+-]\d+(?:\.\d+)?", text):
        return "'" + text
    return text


def _strip_percent(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    if text.endswith("%"):
        candidate = text[:-1].strip()
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", candidate):
            return candidate
    return text


def _derived_export_taxes(header: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Derive exact per-row GST amounts at export time only when unprinted on rows and verified by footer totals."""
    from decimal import ROUND_HALF_UP
    from backend.validation import derive_line_taxes_exact, to_decimal

    if not items:
        return {}
    taxable_total = to_decimal(header.get("taxable_total"))
    net_sum = sum((to_decimal(it.get("net_amount")) or Decimal("0")) for it in items)
    base_key = "net_amount" if (
        taxable_total is not None
        and all(to_decimal(it.get("net_amount")) is not None for it in items)
        and abs(net_sum - taxable_total) <= Decimal("0.05")
    ) else "taxable_value"
    derived: dict[str, list[str]] = {}
    for amt_key, rate_key, hdr_key in (
        ("cgst_amount", "cgst_rate", "cgst_total"),
        ("sgst_amount", "sgst_rate", "sgst_total"),
        ("igst_amount", "igst_rate", "igst_total"),
    ):
        if any(str(it.get(amt_key) or "").strip() for it in items):
            continue
        hdr_tax = to_decimal(header.get(hdr_key))
        if hdr_tax is None or hdr_tax <= 0:
            continue
        rates = {to_decimal(_strip_percent(it.get(rate_key))) for it in items if str(it.get(rate_key) or "").strip()}
        if len(rates) > 1:
            continue
        if len(rates) == 1:
            rate = next(iter(rates))
            if rate is None or rate <= 0:
                continue
            base_sum = sum((to_decimal(it.get(base_key)) or Decimal("0")) for it in items)
            expected = (base_sum * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if abs(expected - hdr_tax) > Decimal("0.05"):
                continue
        alloc = derive_line_taxes_exact(items, hdr_tax, base_key=base_key)
        if all(x is not None for x in alloc) and sum(alloc, Decimal("0")) == hdr_tax:
            derived[f"item.{amt_key}"] = [f"{x:.2f}" for x in alloc]
    return derived


def build_rows_for_template(
    *,
    template: dict[str, Any],
    header: dict[str, Any],
    items: list[dict[str, Any]],
    supplier: dict[str, Any] | None = None,
) -> tuple[list[str], list[list[str]]]:
    headers: list[str] = template.get("headers") or []
    sample_row: list[str] = template.get("sample_row") or []
    mapping: dict[str, str] = template.get("mapping") or {}
    raw_code_map = (supplier or {}).get("product_code_map") or {}
    code_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_code_map.items() if str(v).strip()}
    opts = {**db.DEFAULT_FORMAT_OPTIONS, **(template.get("format_options") or {})}
    derived_taxes = _derived_export_taxes(header, items) if opts["derive_line_taxes"] else {}

    numeric_sources = {
        "item.purchase_rate", "item.billing_rate", "item.ptr", "item.pts", "item.mrp",
        "item.discount_amount", "item.taxable_value",
        "item.cgst_amount", "item.sgst_amount", "item.igst_amount", "item.net_amount",
        "header.taxable_total", "header.cgst_total", "header.sgst_total", "header.igst_total",
        "header.round_off", "header.invoice_total",
    }
    raw_id_sources = {
        "header.invoice_number", "header.supplier_gstin", "header.buyer_gstin",
        "item.batch_number", "item.hsn_code", "item.material_code",
    }

    def _apply_decimal_mode(value: Any, mode: str) -> str | None:
        text = "" if value is None else str(value).strip().replace(",", "")
        if not text or not re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)", text):
            return None
        dec = Decimal(text)
        if mode == "fixed_2":
            return f"{dec:.2f}"
        if mode == "integer":
            return str(int(dec)) if dec == dec.to_integral_value() else format(dec.normalize(), "f")
        if mode == "strip_zeros":
            norm = format(dec.normalize(), "f")
            return norm.rstrip(".") if "." in norm and norm.endswith(".") else norm
        return None

    output_rows: list[list[str]] = []
    seq_start, seq_step = 10, 10
    for idx, item in enumerate(items):
        row: list[str] = []
        for col_idx, col in enumerate(headers):
            source = mapping.get(col, "blank")
            sample = sample_row[col_idx] if col_idx < len(sample_row) else ""
            if source == "blank":
                row.append("")
            elif source == "constant.value":
                row.append(str(mapping.get(f"{col}__fixed", "")))
            elif source == "system.sequence":
                width = len(sample.strip()) if sample.strip().isdigit() else 6
                row.append(str(seq_start + seq_step * idx).zfill(width))
            else:
                val = derived_taxes[source][idx] if source in derived_taxes else _get_field_value(source, header, item, code_map)
                if source in ("item.cgst_rate", "item.sgst_rate", "item.igst_rate"):
                    val = _strip_percent(val)
                if source in ("header.invoice_date", "header.due_date"):
                    val = _date_for_export(val, template.get("date_format") or (supplier or {}).get("default_date_format"))
                if source in raw_id_sources:
                    row.append("" if val is None else str(val))
                elif source == "item.discount_percent" and opts["disc_percent_mode"] != "preserve":
                    formatted = _apply_decimal_mode(_strip_percent(val), opts["disc_percent_mode"])
                    row.append(formatted if formatted is not None else _format_like_sample(val, sample))
                elif source in numeric_sources and opts["decimal_mode"] != "preserve":
                    formatted = _apply_decimal_mode(val, opts["decimal_mode"])
                    row.append(formatted if formatted is not None else _format_like_sample(val, sample))
                else:
                    row.append(_format_like_sample(val, sample))
        output_rows.append(row)
    return headers, output_rows


def render_csv_bytes(headers: list[str], rows: list[list[str]], encoding: str = "utf-8-sig", *, exact: bool = False) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    for row in [headers, *rows]:
        writer.writerow(row if exact else [spreadsheet_cell(cell) for cell in row])
    safe_encoding = encoding if encoding in ("utf-8-sig", "utf-8", "cp1252") else "utf-8-sig"
    return buf.getvalue().encode(safe_encoding, errors="replace")


def render_xlsx_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    """
    Export exact headers and rows as an Excel (.xlsx) workbook.
    Every cell is written as an explicit string with '@' text format when it contains
    leading zeros or separators ('/', '-') so Excel never strips zeros or mangles invoice numbers.
    """
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Invoice"
    for r_idx, row in enumerate([headers, *rows], start=1):
        for c_idx, val in enumerate(row, start=1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.value = "" if val is None else str(val)
            cell.data_type = "s"
            cell.number_format = "@"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def generate_and_store_export(
    *,
    group_id: str,
    template: dict[str, Any],
    header: dict[str, Any],
    items: list[dict[str, Any]],
    supplier: dict[str, Any] | None,
    generated_by: str,
    conn: Any = None,
    file_format: str = "csv",
    partial: bool = False,
) -> dict[str, Any]:
    config.ensure_data_dirs()
    headers, rows = build_rows_for_template(
        template=template,
        header=header,
        items=items,
        supplier=supplier,
    )
    encoding = template.get("encoding") or "utf-8-sig"
    is_excel = file_format == "xlsx"
    content = (render_xlsx_bytes(headers, rows) if is_excel else
               render_csv_bytes(headers, rows, encoding=encoding, exact=file_format == "import"))

    inv_no = header.get("invoice_number") or group_id
    safe_inv = re.sub(r"[^a-zA-Z0-9_-]", "_", str(inv_no))[:60]
    export_id = db.new_id("exp")
    suffix = "_exact.csv" if file_format == "import" else ".xlsx" if is_excel else ".csv"
    filename = ("PARTIAL_" if partial else "") + f"{safe_inv}_MediFlow{suffix}"
    file_path = config.EXPORTS_DIR / f"{export_id}_{filename}"
    file_path.write_bytes(content)

    now = db.utc_now()
    with (nullcontext(conn) if conn is not None else db.get_conn()) as conn:
        conn.execute(
            """
            INSERT INTO generated_exports
            (id, group_id, template_id, filename, file_path, row_count, generated_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (export_id, group_id, template["id"], filename, str(file_path), len(rows), generated_by, now),
        )
        conn.execute(
            "UPDATE invoice_groups SET status = 'exported', updated_at = ? WHERE id = ?",
            (now, group_id),
        )
    return {
        "id": export_id,
        "group_id": group_id,
        "template_id": template["id"],
        "filename": filename,
        "file_path": str(file_path),
        "row_count": len(rows),
        "content": content,
        "media_type": XLSX_TYPE if is_excel else "text/csv; charset=utf-8",
    }

