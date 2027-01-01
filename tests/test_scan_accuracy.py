from PIL import Image
from backend import orientation
from backend.validation import to_decimal, validate_group


def test_orientation_requires_clear_margin(monkeypatch):
    monkeypatch.setattr(orientation.shutil, "which", lambda *_: "tesseract")
    scores = iter([(2, 0), (29, 1), (120, 9), (7, 0),
                   (40, 4), (54, 5), (51, 5), (0, 0)])
    monkeypatch.setattr(orientation, "_score", lambda *_: next(scores))
    image = Image.new("L", (900, 1600))
    assert orientation.reading_rotation(image)[0] == 270
    assert orientation.reading_rotation(image)[0] == 0
    monkeypatch.setattr(orientation.shutil, "which", lambda *_: None)
    assert orientation.reading_rotation(image)[0] == 0


def test_reject_digit_corruption():
    assert to_decimal("₹1,23,456.00") == 123456
    assert to_decimal("12,34") is None
    assert to_decimal("1O.00") is None
    assert to_decimal("1e4") is None
    assert to_decimal("0.00") == 0


def test_printed_count_dates_tax_and_missing_net():
    row = dict(id="one", source_photo_id="p", item_name="Example", batch_number="MAY-28",
               expiry_date="EXPIRED", paid_quantity="1O", taxable_value="100", cgst_rate="2.5",
               cgst_amount="3.00")
    page = dict(id="p", role="invoice_page", page_order=1, identity={"printed_row_count": 2})
    status, issues, _ = validate_group(group={}, pages=[page], batches=[], items=[row],
                                       header={"invoice_total": "103", "supplier_name": "Example",
                                               "invoice_number": "001"})
    codes = {issue["code"] for issue in issues}
    assert status == "error"
    assert {"ROW_COUNT_MISMATCH", "INVALID_NUMBER", "BATCH_LOOKS_LIKE_DATE", "UNREADABLE_EXPIRY",
            "TAX_RATE_MISMATCH", "INCOMPLETE_NET_TOTAL"} <= codes
    assert row["paid_quantity"] == "1O"


def test_quantity_check_uses_selected_mapping_and_preserves_zero():
    row = dict(id="one", item_name="Example", invoice_quantity="10", bonus_quantity="10")
    def check(source):
        _, issues, _ = validate_group(group={}, pages=[], batches=[], items=[row], header={},
                                      export_mapping={"Qty": source})
        return {issue["code"] for issue in issues}

    assert "EMPTY_EXPORT_QUANTITY" not in check("item.invoice_quantity")
    assert "EMPTY_EXPORT_QUANTITY" in check("item.paid_quantity")
    row["paid_quantity"] = "0"
    assert "EMPTY_EXPORT_QUANTITY" not in check("item.paid_quantity")


def test_serial_gap_is_flagged_even_if_row_count_agrees():
    page = dict(id="p", role="invoice_page", page_order=1, identity={"printed_row_count": 2})
    rows = [dict(id=str(n), source_photo_id="p", row_number=n) for n in (7, 9)]
    _, issues, _ = validate_group(group={}, pages=[page], batches=[], items=rows, header={})
    assert "ROW_SEQUENCE" in {issue["code"] for issue in issues}
    rows[1]["row_number"] = 8
    _, issues, _ = validate_group(group={}, pages=[page], batches=[], items=rows, header={})
    assert "ROW_SEQUENCE" not in {issue["code"] for issue in issues}


def test_score_keeps_missing_and_ambiguous_serials_in_denominator():
    from score_scan import score
    reference = {"page": {str(i): {"invoice_quantity": "1", "expiry_date": "FEB-28"} for i in range(1, 4)}}
    rows = [dict(sha256="page", row_number=n, invoice_quantity="1.0", expiry_date="Feb-28") for n in (1, 2, 2, 4)]
    result = score(reference, rows)
    assert result["expected_rows"] == 3 and result["matched_all_scored_fields"] == 1
    assert result["missing_serials"] == result["ambiguous_serials"] == result["unexpected_rows"] == 1
    assert result["fields"]["invoice_quantity"] == {"matched": 1, "expected": 3}
    assert score(reference, [])["missing_serials"] == 3
