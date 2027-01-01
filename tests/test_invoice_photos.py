"""Redacted fixtures for rotated multi-supplier scans. No invoice images required."""
import pytest
from pydantic import ValidationError

from backend.ocr.base import OcrLine, OcrPageResult
from backend.ocr.field_extractor import extract_labeled_fields, reconcile_page_header
from backend.ocr.table_extractor import extract_table_rows_from_ocr, reconcile_trade_prices
from backend.schemas import ExtractedHeader, PageIdentityOutput, SinglePageResponse
from backend.review_policy import CORRECTION_REQUIRED
from backend.validation import validate_group


def _page(*cells):
    lines = []
    for x, y, text in cells:
        box = [x, y, x + 60, y + 20]
        lines.append(OcrLine(text, box, box, .99))
    return OcrPageResult("paddleocr-js", 1, 1100, 800, 1100, 800, "", lines=lines)


@pytest.mark.parametrize("schema", [PageIdentityOutput, SinglePageResponse])
def test_printed_page_fraction(schema):
    data = dict(photo_index=1, doc_type="invoice_header", header={}, items=[], page_number="1/2")
    read = schema.model_validate(data)
    assert (read.page_number, read.total_pages) == (1, 2)
    assert data["page_number"] == "1/2"
    for bad in [dict(total_pages=3), dict(page_number="3/2"), dict(page_number="0/2")]:
        with pytest.raises(ValidationError):
            schema.model_validate({**data, **bad})


def test_combined_label_preserves_invoice_slashes_and_ignores_customer_document():
    fields = extract_labeled_fields(_page(
        (50, 10, "Party Doc. No/Date:REF-400/19.12.2026"),
        (50, 40, "Doc. No/Date"), (150, 42, ": AB/42/29.12.2026"),
        (50, 80, "PO Ref. Date: 12.12.2026"), (50, 120, "Cust. PO Ref.: 022-A"),
    ))
    assert fields["invoice_date"]["value"] == "29.12.2026"
    assert fields["order_number"]["value"] == "022-A"
    header = ExtractedHeader(invoice_number="AB/42/29.12.2026", invoice_date="29.12.2026")
    assert reconcile_page_header(header, fields)
    assert header.invoice_number == "AB/42"
    header.invoice_number = "OTHER/42"
    assert not reconcile_page_header(header, fields)


def test_seller_pan_rejects_background_gstin_and_due_date_swap():
    fields = extract_labeled_fields(_page(
        (0, 10, "GSTIN: 27AAACZ1513C1ZT"), (0, 120, "PAN: AAACL1069K"),
        (0, 144, "GSTIN No.: 27AAACL1069K1ZF"), (0, 180, "Invoice No.: A-102"),
        (0, 210, "Invoice Date: 29.12.2026"), (0, 240, "Due Date: 19.01.2027"),
        (0, 270, "Cust. GSTIN No.: 27AANFS0213N1Z2"), (0, 300, "GSTIN: 27AANFS0213N1ZZ"),
    ))
    assert fields["supplier_gstin"]["value"] == "27AAACL1069K1ZF"
    assert fields["buyer_gstin"]["value"] == "27AANFS0213N1ZZ"
    header = ExtractedHeader(invoice_date="19.01.2027", due_date="19.01.2027",
                             supplier_gstin="27AAACL1069K1ZF", invoice_number="Other")
    assert not reconcile_page_header(header, fields)
    header.invoice_number = "A-102"
    assert reconcile_page_header(header, fields)
    assert header.invoice_date == "29.12.2026"


def test_anchor_on_batch_and_expiry_without_merging_products_or_inventing_prices():
    ocr = _page(
        (20, 20, "Description"), (250, 20, "Batch"), (380, 20, "Expiry"),
        (520, 20, "Trade"), (650, 20, "TP/ PTR Value"), (800, 20, "PTS"),
        (10, 60, "Example A"), (250, 60, "X001"), (380, 62, "05.2029"), (520, 63, "141.60"),
        (10, 80, "Cartridge"), (10, 104, "Example B"), (250, 104, "X002"),
        (380, 104, "06/2029"), (520, 104, "10.00"),
    )
    rows = extract_table_rows_from_ocr(ocr)
    assert [(r.batch_number_raw, r.expiry_date_raw) for r in rows] == [("X001", "05.2029"), ("X002", "06/2029")]
    page = SinglePageResponse.model_validate(dict(
        doc_type="invoice_header", header={}, items=[
            dict(item_name="Example A", batch_number="X001", paid_quantity="50", ptr="7080.00",
                 mrp="177", billing_rate="141.60"),
            dict(item_name="Example B", batch_number="OTHER", paid_quantity="2", ptr="20", billing_rate="10"),
        ],
    ))
    _, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": .99}, header={},
        pages=[], batches=[], items=[dict(item.model_dump(), id=str(i)) for i, item in enumerate(page.items)],
    )
    assert "PTR_IS_LINE_TOTAL" in CORRECTION_REQUIRED & {issue["code"] for issue in issues}
    assert reconcile_trade_prices(page.items, ocr)
    assert [item.ptr for item in page.items] == ["141.60", "20"]


def test_combined_rate_pts_requires_independent_price_agreement():
    ocr = _page(
        (20, 20, "Description"), (250, 20, "Batch"), (380, 20, "Expiry"), (560, 20, "Rate/PTS"),
        (10, 60, "Example A"), (250, 60, "X001"), (380, 62, "05.2029"), (560, 63, "44.67"),
        (10, 104, "Example B"), (250, 104, "X002"), (380, 104, "06/2029"), (560, 104, "10.00"),
    )
    page = SinglePageResponse.model_validate(dict(
        doc_type="invoice_header", header={}, items=[
            dict(item_name="Example A", batch_number="X001", billing_rate="44.67"),
            dict(item_name="Example B", batch_number="X002", billing_rate="12.00"),
        ],
    ))
    assert reconcile_trade_prices(page.items, ocr)
    assert [item.pts for item in page.items] == ["44.67", None]
