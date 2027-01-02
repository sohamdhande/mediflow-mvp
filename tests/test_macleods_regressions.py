from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend import app as app_mod
from backend import auth, config, db
from backend.validation import validate_group


def _macleods_clean_items() -> list[dict]:
    return [
        {"id": "i1", "item_name": "ACCUZON PLUS 1.5 GM", "hsn_code": "30042019", "material_code": "FG000258", "manufacturer_name": "PRBP", "batch_number": "CSDP26115", "expiry_date": "08/2028", "paid_quantity": "60", "mrp": "249.50", "ptr": "190.10", "billing_rate": "171.09", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "2053.08", "net_amount": "2053.08", "source_page": 1, "row_number": 1},
        {"id": "i2", "item_name": "ACCUZON PLUS 375", "hsn_code": "30042019", "material_code": "FG000256", "manufacturer_name": "MPL", "batch_number": "18260234A", "expiry_date": "12/2027", "paid_quantity": "50", "mrp": "84.13", "ptr": "64.10", "billing_rate": "57.69", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1326.87", "net_amount": "1326.87", "source_page": 1, "row_number": 2},
        {"id": "i3", "item_name": "ACCUZON PLUS 750", "hsn_code": "30042019", "material_code": "FG000257", "manufacturer_name": "MPL", "batch_number": "18263921B", "expiry_date": "07/2028", "paid_quantity": "30", "mrp": "130.31", "ptr": "99.28", "billing_rate": "89.35", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1233.03", "net_amount": "1233.03", "source_page": 1, "row_number": 3},
        {"id": "i4", "item_name": "BIONECT", "hsn_code": "30049099", "material_code": "FG011152", "manufacturer_name": "MPL", "batch_number": "18264203A", "expiry_date": "08/2029", "paid_quantity": "10", "mrp": "199.65", "ptr": "152.11", "billing_rate": "136.90", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1245.79", "net_amount": "1245.79", "source_page": 1, "row_number": 4},
        {"id": "i5", "item_name": "MACPRED 125", "hsn_code": "30043912", "material_code": "FG016287", "manufacturer_name": "SRHPL", "batch_number": "MFDF03", "expiry_date": "08/2028", "paid_quantity": "25", "mrp": "399.28", "ptr": "304.22", "billing_rate": "273.80", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "4928.40", "net_amount": "4928.40", "source_page": 1, "row_number": 5},
        {"id": "i6", "item_name": "MACTAX 1 GM", "hsn_code": "30042019", "material_code": "FG013657", "manufacturer_name": "MPL", "batch_number": "18264953A", "expiry_date": "10/2028", "paid_quantity": "50", "mrp": "42.93", "ptr": "32.71", "billing_rate": "29.44", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1236.48", "net_amount": "1236.48", "source_page": 1, "row_number": 6},
        {"id": "i7", "item_name": "ZONAMAX ES", "hsn_code": "30042019", "material_code": "FG000284", "manufacturer_name": "MPL", "batch_number": "18264580A", "expiry_date": "09/2028", "paid_quantity": "20", "mrp": "303.18", "ptr": "230.99", "billing_rate": "207.89", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1372.07", "net_amount": "1372.07", "source_page": 1, "row_number": 7},
    ]


def test_macleods_bad_export_is_caught_with_hard_errors():
    items = _macleods_clean_items()
    # Reproduce the exact shifted net amounts, subtotal on last row, HSN-as-item-code, and batch-as-manufacturer.
    shifted_nets = ["1326.87", "1233.03", "1245.79", "4928.40", "1236.48", "1372.07", "13395.72"]
    for it, net in zip(items, shifted_nets):
        it["net_amount"] = net
        it["material_code"] = it["hsn_code"]
        it["manufacturer_name"] = it["batch_number"]

    header = {
        "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
        "supplier_gstin": "27AAACS0213N1ZZ",  # bad checksum
        "buyer_gstin": "27AANFS0213N",        # truncated 12 chars
        "invoice_number": "2614021284-15",
        "invoice_date": "28/12/2026",
        "buyer_name": "Saraswati Medical",
        "taxable_total": "13395.72",
        "cgst_total": "334.89",
        "sgst_total": "334.89",
    }
    status, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header=header,
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 3}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    codes = {i["code"] for i in issues}
    assert status == "error"
    assert "SUBTOTAL_IN_MEDICINE_ROW" in codes
    assert "ITEM_CODE_IS_HSN" in codes
    assert "MANUFACTURER_LOOKS_LIKE_BATCH" in codes
    assert "INVALID_SUPPLIER_GSTIN" in codes
    assert "INVALID_BUYER_GSTIN" in codes


def test_macleods_clean_page_has_zero_financial_warnings():
    items = _macleods_clean_items()
    header = {
        "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
        "supplier_gstin": "27AAACM4100C1Z9",
        "buyer_gstin": "27AANFS0213N1ZZ",
        "invoice_number": "2614021284-15",
        "invoice_date": "28/12/2026",
        "buyer_name": "Saraswati Medical & General Stores",
        "taxable_total": "13395.72",
        "cgst_total": "334.89",
        "sgst_total": "334.89",
        "invoice_total": None,
    }
    _, issues, missing = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99, "expected_total_pages": 3},
        header=header,
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 3}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    assert missing == [2, 3]
    bad_fin = {
        i["code"]
        for i in issues
        if i["code"] in (
            "TAX_RATE_MISMATCH", "ITEM_TAX_SUM_MISMATCH", "CGST_TOTAL_MISMATCH",
            "SGST_TOTAL_MISMATCH", "TAXABLE_TOTAL_MISMATCH", "SUBTOTAL_IN_MEDICINE_ROW",
            "INVOICE_TOTAL_MISMATCH", "INVALID_SUPPLIER_GSTIN", "INVALID_BUYER_GSTIN",
        )
    }
    assert bad_fin == set()


def test_tax_inclusive_footer_total_accepts_pre_tax_item_nets():
    items = _macleods_clean_items()
    header = {
        "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
        "supplier_gstin": "27AAACM4100C1Z9",
        "buyer_gstin": "27AANFS0213N1ZZ",
        "invoice_number": "2614021284-15",
        "invoice_date": "28/12/2026",
        "buyer_name": "Saraswati Medical & General Stores",
        "taxable_total": "13395.72",
        "cgst_total": "334.89",
        "sgst_total": "334.89",
        "invoice_total": "14065.50",  # 13395.72 + 334.89 + 334.89
    }
    status, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header=header,
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    assert status == "verified", issues
    assert issues == []


def test_confirm_evidence_rejects_invalid_gstin_checksum(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "macleods_auth.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.ensure_data_dirs()
    db.init_db()
    pw = auth.hash_password("OpPass1!")
    monkeypatch.setenv("AUTH_USERS_JSON", json.dumps({"op1": {"hash": pw, "role": "operator"}}))
    auth._sessions.clear()

    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_m', 'op1', 'completed', ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_m', 'ses_m', 'Macleods', 'error', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, buyer_gstin, updated_at) VALUES ('grp_m', '27AANFS0213N', ?)", (now,))
        conn.execute(
            "INSERT INTO critical_field_evidence (id, group_id, field_name, raw_value, status, confirmed, updated_at) VALUES ('cfe_bg', 'grp_m', 'buyer_gstin', '27AANFS0213N', 'review', 0, ?)",
            (now,),
        )

    client = TestClient(app_mod.app)
    assert client.post("/api/auth/login", json={"username": "op1", "password": "OpPass1!"}, headers={"Origin": "http://testserver"}).status_code == 200
    r_bad = client.post("/api/groups/grp_m/evidence/buyer_gstin/confirm", headers={"Origin": "http://testserver"})
    assert r_bad.status_code == 422

    # Valid GSTIN checksum is accepted.
    r_ok = client.patch(
        "/api/groups/grp_m/evidence/buyer_gstin",
        json={"raw_value": "27AANFS0213N1ZZ"},
        headers={"Origin": "http://testserver"},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["status"] == "verified"


def test_macleods_full_ground_truth_math_and_derived_taxes():
    from decimal import Decimal
    from backend.validation import derive_line_taxes_exact

    gt = [
        ("FG000258", "30042019", "ACCUZON PLUS 1.5 GM", "CSDP26115", "08/2028", "60", "10265.40", "80", "8212.32", "2053.08", "51.33"),
        ("FG000256", "30042019", "ACCUZON PLUS 375",    "18260234A", "12/2027", "50", "2884.50",  "54", "1557.63", "1326.87", "33.17"),
        ("FG000257", "30042019", "ACCUZON PLUS 750",    "18263921B", "07/2028", "30", "2680.50",  "54", "1447.47", "1233.03", "30.83"),
        ("FG011152", "30049099", "BIONECT",             "18264203A", "08/2029", "10", "1369.00",  "9",  "123.21",  "1245.79", "31.14"),
        ("FG016287", "30043912", "MACPRED 125",         "MFDF03",    "08/2028", "25", "6845.00",  "28", "1916.60", "4928.40", "123.21"),
        ("FG013657", "30042019", "MACTAX 1 GM",         "18264953A", "10/2028", "50", "1472.00",  "16", "235.52",  "1236.48", "30.91"),
        ("FG000284", "30042019", "ZONAMAX ES",          "18264580A", "09/2028", "20", "4157.80",  "67", "2785.73", "1372.07", "34.30"),
    ]
    assert sum(Decimal(r[6]) for r in gt) == Decimal("29674.20")
    assert sum(Decimal(r[8]) for r in gt) == Decimal("16278.48")
    assert sum(Decimal(r[9]) for r in gt) == Decimal("13395.72")
    for r in gt:
        assert Decimal(r[6]) - Decimal(r[8]) == Decimal(r[9])

    items = [{"taxable_value": r[9], "net_amount": r[9]} for r in gt]
    derived_cgst = derive_line_taxes_exact(items, "334.89")
    assert [str(x) for x in derived_cgst] == [r[10] for r in gt]
    assert sum(derived_cgst) == Decimal("334.89")


def test_csv_strips_commas_blocks_tax_as_roundoff_and_maps_serial():
    from backend import csv_engine, db

    assert db.DEFAULT_COLUMN_MAP["item serial no"] == "item.row_number"
    assert csv_engine._format_like_sample("1,245.79", "12.50") == "1245.79"
    # Never copy invoice-level CGST/SGST total into round_off.
    assert csv_engine._get_field_value(
        "header.round_off",
        {"round_off": "334.89", "cgst_total": "334.89", "sgst_total": "334.89"},
        {"item_name": "BIONECT"},
        {},
    ) == ""


def test_label_aware_field_extractor_separates_tax_inv_sap_inv_po_and_cust_code():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.field_extractor import extract_labeled_fields

    ocr = OcrPageResult(
        engine="paddleocr-js",
        page_number=1,
        width=1000,
        height=1400,
        orig_width=1000,
        orig_height=1400,
        full_text="",
        lines=[
            OcrLine(text="TAX INV NO.: 261402128415", bbox=[20, 20, 400, 50], orig_bbox=[20, 20, 400, 50], confidence=0.98),
            OcrLine(text="SAP INV NO.: 9001727697", bbox=[20, 60, 400, 90], orig_bbox=[20, 60, 400, 90], confidence=0.97),
            OcrLine(text="PO NO.: 2515", bbox=[20, 100, 300, 130], orig_bbox=[20, 100, 300, 130], confidence=0.96),
            OcrLine(text="CUSTOMER CODE: 1006029", bbox=[20, 140, 400, 170], orig_bbox=[20, 140, 400, 170], confidence=0.99),
        ],
    )
    fields = extract_labeled_fields(ocr)
    assert fields["invoice_number"]["value"] == "261402128415"
    assert fields["sap_invoice_number"]["value"] == "9001727697"
    assert fields["order_number"]["value"] == "2515"
    assert fields["buyer_code"]["value"] == "1006029"


def test_gross_minus_discount_matches_taxable_total_without_false_warning():
    items = _macleods_clean_items()
    gross_vals = ["10265.40", "2884.50", "2680.50", "1369.00", "6845.00", "1472.00", "4157.80"]
    disc_vals = ["8212.32", "1557.63", "1447.47", "123.21", "1916.60", "235.52", "2785.73"]
    for it, gv, dv in zip(items, gross_vals, disc_vals):
        it["taxable_value"] = gv
        it["discount_amount"] = dv
    header = {
        "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
        "supplier_gstin": "27AAACM4100C1Z9",
        "buyer_gstin": "27AANFS0213N1ZZ",
        "invoice_number": "261402128415",
        "invoice_date": "30/12/2026",
        "buyer_name": "SARASWATI MEDICAL & GENERAL STORES",
        "taxable_total": "13395.72",
        "cgst_total": "334.89",
        "sgst_total": "334.89",
    }
    _, issues, missing = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99, "expected_total_pages": 3},
        header=header,
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 3}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    assert missing == [2, 3]
    assert "TAXABLE_TOTAL_MISMATCH" not in {i["code"] for i in issues}


def test_vertical_colon_prefixed_gstins_and_plain_date_extract_cleanly():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.field_extractor import extract_labeled_fields

    ocr = OcrPageResult(
        engine="paddleocr-js",
        page_number=1,
        width=899,
        height=1599,
        orig_width=899,
        orig_height=1599,
        full_text="",
        lines=[
            OcrLine(text="GST ADDRESS: SHOP NO.01", bbox=[626, 65, 645, 420], orig_bbox=[626, 65, 645, 420], confidence=0.97),
            OcrLine(text="GST NO.", bbox=[734, 70, 750, 127], orig_bbox=[734, 70, 750, 127], confidence=0.99),
            OcrLine(text=":27AAACM4100C1Z9", bbox=[732, 169, 750, 306], orig_bbox=[732, 169, 750, 306], confidence=0.99),
            OcrLine(text="GST NO.", bbox=[671, 422, 687, 482], orig_bbox=[671, 422, 687, 482], confidence=0.99),
            OcrLine(text=":27AANFS0213N1ZZ", bbox=[669, 522, 690, 653], orig_bbox=[669, 522, 690, 653], confidence=0.98),
            OcrLine(text="DUE DATE: 19/01/2027", bbox=[661, 947, 679, 1082], orig_bbox=[661, 947, 679, 1082], confidence=0.98),
            OcrLine(text="DATE: 30/12/2026", bbox=[676, 948, 692, 1059], orig_bbox=[676, 948, 692, 1059], confidence=0.99),
        ],
    )
    fields = extract_labeled_fields(ocr)
    assert fields["supplier_gstin"]["value"] == "27AAACM4100C1Z9"
    assert fields["buyer_gstin"]["value"] == "27AANFS0213N1ZZ"
    assert fields["invoice_date"]["value"] == "30/12/2026"
    assert fields["due_date"]["value"] == "19/01/2027"


def test_price_ratio_outlier_catches_digit_error_without_hardcoding():
    items = [
        {"id": "1", "item_name": "ACCUZON PLUS 1.5 GM", "batch_number": "CSDP26115", "expiry_date": "08/2028", "paid_quantity": "60", "billing_rate": "171.09", "ptr": "199.10", "net_amount": "2053.08"},
        {"id": "2", "item_name": "ACCUZON PLUS 375",    "batch_number": "18260234A", "expiry_date": "12/2027", "paid_quantity": "50", "billing_rate": "57.69",  "ptr": "64.10",  "net_amount": "1326.87"},
        {"id": "3", "item_name": "ACCUZON PLUS 750",    "batch_number": "18263921B", "expiry_date": "07/2028", "paid_quantity": "30", "billing_rate": "89.35",  "ptr": "99.28",  "net_amount": "1233.03"},
        {"id": "4", "item_name": "BIONECT",             "batch_number": "18264203A", "expiry_date": "08/2029", "paid_quantity": "10", "billing_rate": "136.90", "ptr": "152.11", "net_amount": "1245.79"},
    ]
    _, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header={"supplier_name": "S", "supplier_gstin": "27AAACM4100C1Z9", "invoice_number": "1", "invoice_date": "30/12/2026", "buyer_name": "B"},
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    outliers = [i for i in issues if i["code"] == "PRICE_RATIO_OUTLIER"]
    assert len(outliers) == 1
    assert outliers[0]["item_id"] == "1"
    assert "199.10" in outliers[0]["message"]
    assert items[0]["row_status"] == "review"
    assert items[1]["row_status"] == "verified"


def test_ir_no_extracts_adjacent_wrapped_hex_line_without_copying_vision():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.field_extractor import extract_labeled_fields

    ocr = OcrPageResult(
        engine="paddleocr-js",
        page_number=1,
        width=899,
        height=1599,
        orig_width=899,
        orig_height=1599,
        full_text="",
        lines=[
            OcrLine(text="IR NO.", bbox=[745, 944, 759, 986], orig_bbox=[745, 944, 759, 986], confidence=0.98),
            OcrLine(text="32edc796824a001fc00f781db777067fe2ef159d2999c58", bbox=[726, 940, 751, 1252], orig_bbox=[726, 940, 751, 1252], confidence=0.99),
        ],
    )
    fields = extract_labeled_fields(ocr)
    assert fields["irn"]["value"] == "32edc796824a001fc00f781db777067fe2ef159d2999c58"


def test_missing_ptr_marks_row_for_review_instead_of_verified():
    items = _macleods_clean_items()
    for it in items:
        it["ptr"] = None
    status, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header={"supplier_name": "MACLEODS PHARMACEUTICALS LTD", "supplier_gstin": "27AAACM4100C1Z9", "invoice_number": "261402128415", "invoice_date": "30/12/2026", "buyer_name": "SARASWATI MEDICAL"},
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    assert status == "review"
    assert sum(1 for i in issues if i["code"] == "MISSING_PTR") == 7
    assert all(it["row_status"] == "review" for it in items)


def test_discount_percent_as_quantity_is_blocked_as_error():
    items = _macleods_clean_items()
    bad_qtys = ["80", "54", "30", "10", "28", "16", "67"]
    discs = ["80", "54", "54", "9", "28", "16", "67"]
    for it, q, d in zip(items, bad_qtys, discs):
        it["paid_quantity"] = q
        it["invoice_quantity"] = q
        it["discount_percent"] = d
    items[-1]["net_amount"] = "13395.72"
    status, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header={
            "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
            "supplier_gstin": "27AAACM4100C1Z9",
            "invoice_number": "261402128415",
            "invoice_date": "30/12/2026",
            "buyer_name": "SARASWATI MEDICAL",
            "taxable_total": "13395.72",
        },
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )
    assert status == "error"
    qty_errors = [i for i in issues if i["code"] == "QTY_IS_DISCOUNT_PERCENT"]
    assert len(qty_errors) == 5
    assert "SUBTOTAL_IN_MEDICINE_ROW" in {i["code"] for i in issues}
    for idx in (0, 1, 4, 5, 6):
        assert items[idx]["row_status"] == "error"


def test_po_number_and_cheque_number_are_extracted_separately():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.field_extractor import extract_labeled_fields

    ocr = OcrPageResult(
        engine="paddleocr-js",
        page_number=1,
        width=1000,
        height=1400,
        orig_width=1000,
        orig_height=1400,
        full_text="",
        lines=[
            OcrLine(text="PO NO.: 2515", bbox=[20, 40, 300, 70], orig_bbox=[20, 40, 300, 70], confidence=0.98),
            OcrLine(text="CHEQUE NO.: 086150", bbox=[20, 80, 350, 110], orig_bbox=[20, 80, 350, 110], confidence=0.99),
        ],
    )
    fields = extract_labeled_fields(ocr)
    assert fields["order_number"]["value"] == "2515"
    assert fields["cheque_number"]["value"] == "086150"


def test_discount_table_recovers_noisy_ocr_lines_and_filters_bad_fg_code():
    from backend.ocr.discount_table import reconcile_table
    from backend.schemas import SinglePageResponse

    # Exact noisy Tesseract strings observed on the real Macleods photograph (both enhanced and unenhanced runs),
    # including glyph noise (`»—-`, `«`, `—«-`), merged/dropped decimals (`6.84500`, `144747`, `415780`),
    # an OCR `O` typo (`FGO000256`, `FGO011152`), and `SGST 2.50 % 43,395.72 334.89`.
    lines = [
        "1 FG000258 30042012 ACCUZONPLUS1.5GM PREP VIAL = CSDP26115 08/2028 0.00 © ©-249.50 19.10 »—-171.09 60 10,265.40 80 —- 8,212.32 250% 250% 0.00% 2,053.08",
        "2 FGO000256 30062019 ACCUZON PLUS 375 MPL VIAL 18260234A 1212027 0.00 84.13 64.10 57.69 50 2,884.50 54 1,557.63 2.50% 250% 0.00% 1,326.87]",
        "3  FG000257 30042019 ACCUZON PLUS 750 MPL VIAL 16263921B 07/2028 0.00 . 130.31 96.28 89.35 30 2,680.50 54 144747 2.50% 2.50% 0.00% 1,233.03",
        "4 FG011152 30049099 BIONECT MPL 15GM 18264203A 08/2029 0,00 199.65 152.11 136.90 10 1,369.00 9 123.21 2.50% 2.50% 0.00% 1,245.79",
        "5 FG016287 30043912 MACPRED 125 SRHPL VIAL MFDFO3 08/2028 0.00 399.28 304,22 «273.80 25 6.84500 28 1,916.60 2.50% 2.50% 0.00 % 4,928.40",
        "6 FG013657 30042019 MACTAX 1 GM MPL VIAL 182649530 10/2028 0.00 42.93 32.71 29.44 50 1,472.00 16 235.52 2.50% 250% 0.00% 1,236.48)",
        "7 FG000284 30042018 ZONAMAX ES MPL VIAL 18264580A 09/2028 0.00 303.18 230,99 —«-207.89 20 415780 67 2,785.73 2.50 % 2.50% 0.00 % 1,372.07",
        "TOTAL: 29,674.20 16,278.48 13,395.72",
        "CGST 2.50 % 13,395.72 334.89",
        "SGST 2.50 % 43,395.72 334.89",
    ]
    bad = SinglePageResponse.model_validate({
        "doc_type": "invoice_header",
        "page_number": 1,
        "total_pages": 3,
        "header": {
            "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
            "supplier_gstin": "27AAACM4100C1Z9",
            "invoice_number": "2614021284-15",
            "invoice_date": "30/12/2026",
            "buyer_name": "SARASWATI MEDICAL & GENERAL STORES",
            "buyer_gstin": "27AANFS0213N1ZZ",
            "taxable_total": "16278.48",
            "cgst_total": "13395.72",
            "sgst_total": "13395.72",
            "invoice_total": "334.89",
        },
        "items": [
            {"source_page": 1, "row_number": 1, "material_code": "30042019", "item_name": "ACCUZON PLUS 1.5 GM", "hsn_code": "30042019", "batch_number": "CSDP26115", "expiry_date": "08/2028", "paid_quantity": "80", "discount_percent": "80", "discount_amount": "8212.32", "billing_rate": "171.09", "ptr": "190.10", "net_amount": "2053.08"},
            {"source_page": 1, "row_number": 2, "material_code": "30042019", "item_name": "ACCUZON PLUS 375", "hsn_code": "30042019", "batch_number": "18260234A", "expiry_date": "12/2027", "paid_quantity": "50", "discount_percent": "54", "discount_amount": "1557.63", "billing_rate": "57.69", "ptr": "64.10", "net_amount": "1233.03"},
            {"source_page": 1, "row_number": 3, "material_code": "30042019", "item_name": "ACCUZON PLUS 750", "hsn_code": "30042019", "batch_number": "18263921B", "expiry_date": "07/2028", "paid_quantity": "30", "discount_percent": "54", "discount_amount": "1447.47", "billing_rate": "89.35", "ptr": "96.28", "net_amount": "1245.79"},
            {"source_page": 1, "row_number": 4, "material_code": "30042099", "item_name": "BIONECT", "hsn_code": "30042099", "batch_number": "18264203A", "expiry_date": "08/2029", "paid_quantity": "10", "discount_percent": "9", "discount_amount": "123.21", "billing_rate": "136.90", "ptr": "152.11", "net_amount": "4928.40"},
            {"source_page": 1, "row_number": 5, "material_code": "30043912", "item_name": "MACPRED 125", "hsn_code": "30043912", "batch_number": "MFDF03", "expiry_date": "08/2028", "paid_quantity": "25", "discount_percent": "28", "discount_amount": "1916.60", "billing_rate": "273.80", "ptr": "304.22", "net_amount": "1236.48"},
            {"source_page": 1, "row_number": 6, "material_code": "30042019", "item_name": "MACTAX 1 GM", "hsn_code": "30042019", "batch_number": "18264953A", "expiry_date": "10/2028", "paid_quantity": "50", "discount_percent": "16", "discount_amount": "235.52", "billing_rate": "29.44", "ptr": "32.71", "net_amount": "1372.07"},
            {"source_page": 1, "row_number": 7, "material_code": "30042019", "item_name": "ZONAMAX ES", "hsn_code": "30042019", "batch_number": "18264580A", "expiry_date": "09/2028", "paid_quantity": "20", "discount_percent": "67", "discount_amount": "2785.73", "billing_rate": "207.89", "ptr": "230.99", "taxable_value": "1,3395.72", "net_amount": "1,3395.72"},
        ],
    })
    assert reconcile_table(bad, lines) is True
    assert [it.paid_quantity for it in bad.items] == ["60", "50", "30", "10", "25", "50", "20"]
    assert [it.discount_percent for it in bad.items] == ["80", "54", "54", "9", "28", "16", "67"]
    assert [it.net_amount for it in bad.items] == ["2053.08", "1326.87", "1233.03", "1245.79", "4928.40", "1236.48", "1372.07"]
    # Dominant `FG\d{6}` codes are restored; HSN copies are never kept; OCR typo `FGO000256` is rejected.
    assert [it.material_code for it in bad.items] == [
        "FG000258", None, "FG000257", "FG011152", "FG016287", "FG013657", "FG000284"
    ]
    assert bad.header.taxable_total == "13395.72"
    assert bad.header.cgst_total == "334.89"
    assert bad.header.sgst_total == "334.89"
    assert bad.header.invoice_total is None

    # Validate: zero shifted-row/HSN/subtotal/tax errors remain; Row 2 blank code & Row 3 smudged PTR stay `review`.
    status, issues, missing = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99, "expected_total_pages": 3},
        header=bad.header.model_dump(),
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 3}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=[dict(it.model_dump(), id=str(i)) for i, it in enumerate(bad.items)],
    )
    assert status == "review"  # pages 2 and 3 missing, Row 2 blank code, Row 3 smudged PTR (all reviewable)
    assert missing == [2, 3]
    codes = {i["code"] for i in issues}
    assert codes == {"MISSING_PAGES", "MISSING_ITEM_CODE", "PRICE_RATIO_OUTLIER"}


def test_discount_table_rejects_unpunctuated_integer_line_and_bad_dominant_code():
    from backend.ocr.discount_table import _read_line

    # Pure integer tokens must never be divided by 100 as cents.
    assert _read_line("1 ACME 100 60 6000 50 3000 2.50% 2.50% 3000") is None


def test_discount_table_repairs_disc_pct_placed_in_bonus_and_shifted_header_totals():
    from backend.ocr.discount_table import reconcile_table
    from backend.schemas import SinglePageResponse

    lines = [
        "1 FG000258 30042019 ACCUZON PLUS 1.5 GM PRBP VIAL CSDP26115 08/2028 0.00 249.50 190.10 171.09 60 10,265.40 80 8,212.32 2.50% 2.50% 0.00% 2,053.08",
        "2 FG000256 30042019 ACCUZON PLUS 375 MPL VIAL 18260234A 12/2027 0.00 84.13 64.10 57.69 50 2,884.50 54 1,557.63 2.50% 2.50% 0.00% 1,326.87",
        "3 FG000257 30042019 ACCUZON PLUS 750 MPL VIAL 18263921B 07/2028 0.00 130.31 99.28 89.35 30 2,680.50 54 1,447.47 2.50% 2.50% 0.00% 1,233.03",
        "4 FG011152 30049099 BIONECT MPL 15GM 18264203A 08/2029 0.00 199.65 152.11 136.90 10 1,369.00 9 123.21 2.50% 2.50% 0.00% 1,245.79",
        "5 FG016287 30043912 MACPRED 125 SRHPL VIAL MFDF03 08/2028 0.00 399.28 304.22 273.80 25 6,845.00 28 1,916.60 2.50% 2.50% 0.00% 4,928.40",
        "6 FG013657 30042019 MACTAX 1 GM MPL VIAL 18264953A 10/2028 0.00 42.93 32.71 29.44 50 1,472.00 16 235.52 2.50% 2.50% 0.00% 1,236.48",
        "7 FG000284 30042019 ZONAMAX ES MPL VIAL 18264580A 09/2028 0.00 303.18 230.99 207.89 20 4,157.80 67 2,785.73 2.50% 2.50% 0.00% 1,372.07",
        "TOTAL: 29,674.20 16,278.48 13,395.72",
        "CGST 2.50 % 13,395.72 334.89",
        "SGST 2.50 % 13,395.72 334.89",
    ]
    # Exact failure pattern from screenshot: DISC % in bonus_quantity, discount_percent=0.00,
    # shifted nets ending in subtotal 13395.72, gross in taxable_total, taxable in cgst/sgst/invoice_total, cgst in igst_total.
    sideways = SinglePageResponse.model_validate({
        "doc_type": "invoice_header",
        "page_number": 1,
        "total_pages": 3,
        "header": {
            "supplier_name": "MACLEODS PHARMACEUTICALS LTD",
            "supplier_gstin": "27AAACM4100C1Z9",
            "invoice_number": "2614021284-15",
            "invoice_date": "30/12/2026",
            "buyer_name": "SARASWATI MEDICAL & GENERAL STORES",
            "buyer_gstin": "27AANFS0213N1ZZ",
            "taxable_total": "29674.20",
            "cgst_total": "13395.72",
            "sgst_total": "13395.72",
            "igst_total": "334.89",
            "invoice_total": "13395.72",
        },
        "items": [
            {"source_page": 1, "row_number": 1, "material_code": "30042019", "item_name": "ACCUZON PLUS 1.5 GM", "hsn_code": "PR6P", "batch_number": "CSDP26115", "expiry_date": "08/2028", "invoice_quantity": "60", "paid_quantity": "60", "bonus_quantity": "80", "discount_percent": "0.00", "billing_rate": "171.09", "ptr": "190.10", "net_amount": "2053.08"},
            {"source_page": 1, "row_number": 2, "material_code": "30042019", "item_name": "ACCUZON PLUS 375", "batch_number": "18260234A", "expiry_date": "12/2027", "invoice_quantity": "50", "paid_quantity": "50", "bonus_quantity": "54", "discount_percent": "0.00", "billing_rate": "57.69", "ptr": "64.10", "net_amount": "1326.87"},
            {"source_page": 1, "row_number": 3, "material_code": "30042019", "item_name": "ACCUZON PLUS 750", "batch_number": "18269321B", "expiry_date": "07/2028", "invoice_quantity": "30", "paid_quantity": "30", "bonus_quantity": "54", "discount_percent": "0.00", "billing_rate": "89.35", "ptr": "99.28", "net_amount": "1245.79"},
            {"source_page": 1, "row_number": 4, "material_code": "30049099", "item_name": "BIONECT", "batch_number": "18264203A", "expiry_date": "08/2029", "invoice_quantity": "10", "paid_quantity": "10", "bonus_quantity": "9", "discount_percent": "0.00", "billing_rate": "136.90", "ptr": "152.11", "net_amount": "4928.40"},
            {"source_page": 1, "row_number": 5, "material_code": "30043912", "item_name": "MACPRED 125", "batch_number": "MFDF03", "expiry_date": "08/2028", "invoice_quantity": "25", "paid_quantity": "25", "bonus_quantity": "28", "discount_percent": "0.00", "billing_rate": "273.80", "ptr": "304.22", "net_amount": "1236.48"},
            {"source_page": 1, "row_number": 6, "material_code": "30042019", "item_name": "MACTAX 1 GM", "batch_number": "18264953A", "expiry_date": "10/2028", "invoice_quantity": "50", "paid_quantity": "50", "bonus_quantity": "16", "discount_percent": "0.00", "billing_rate": "29.44", "ptr": "32.71", "net_amount": "1372.07"},
            {"source_page": 1, "row_number": 7, "material_code": "30042019", "item_name": "ZONAMAX ES", "batch_number": "18264580A", "expiry_date": "09/2028", "invoice_quantity": "20", "paid_quantity": "20", "bonus_quantity": "67", "discount_percent": "0.00", "billing_rate": "207.89", "ptr": "230.99", "net_amount": "13395.72"},
        ],
    })
    assert reconcile_table(sideways, lines) is True
    assert all(it.bonus_quantity is None for it in sideways.items)
    assert [it.discount_percent for it in sideways.items] == ["80", "54", "54", "9", "28", "16", "67"]
    assert [it.net_amount for it in sideways.items] == [
        "2053.08", "1326.87", "1233.03", "1245.79", "4928.40", "1236.48", "1372.07"
    ]
    assert [it.material_code for it in sideways.items] == [
        "FG000258", "FG000256", "FG000257", "FG011152", "FG016287", "FG013657", "FG000284"
    ]
    assert sideways.header.taxable_total == "13395.72"
    assert sideways.header.cgst_total == "334.89"
    assert sideways.header.sgst_total == "334.89"
    assert sideways.header.igst_total is None
    assert sideways.header.invoice_total is None


def test_orientation_reports_timeout_clearly(monkeypatch):
    import subprocess
    from PIL import Image
    from backend import orientation

    monkeypatch.setattr(orientation.shutil, "which", lambda *_: "tesseract")
    calls = {"n": 0}

    def fake_score(img, binary):
        calls["n"] += 1
        if calls["n"] == 2:
            raise subprocess.TimeoutExpired("tesseract", 30)
        return (5, 0)

    monkeypatch.setattr(orientation, "_score", fake_score)
    angle, note = orientation.reading_rotation(Image.new("RGB", (899, 1599)))
    assert angle == 0
    assert "timed out" in (note or "").lower()


def test_cell_rows_extracts_code_prefixed_name_and_tp_ptr_without_mfgr_or_pack():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.table_extractor import extract_table_rows_from_ocr, reconcile_trade_prices
    from backend.schemas import ExtractedMedicineRow

    ocr = OcrPageResult(
        engine="paddleocr-js",
        page_number=1,
        width=1599,
        height=899,
        orig_width=1599,
        orig_height=899,
        full_text="",
        lines=[
            OcrLine(text="DESCRIPTION", bbox=[259, 374, 341, 390], orig_bbox=[259, 374, 341, 390], confidence=0.99),
            OcrLine(text="MFGR", bbox=[381, 374, 420, 388], orig_bbox=[381, 374, 420, 388], confidence=0.99),
            OcrLine(text="PACK", bbox=[431, 365, 471, 382], orig_bbox=[431, 365, 471, 382], confidence=0.99),
            OcrLine(text="BATCH", bbox=[504, 363, 552, 381], orig_bbox=[504, 363, 552, 381], confidence=0.99),
            OcrLine(text="EXPIRY", bbox=[592, 363, 640, 380], orig_bbox=[592, 363, 640, 380], confidence=0.99),
            OcrLine(text="T.P.", bbox=[783, 373, 813, 388], orig_bbox=[783, 373, 813, 388], confidence=0.99),
            # Row 1
            OcrLine(text="FG000258 30042019 ACCUZON PLUS 1.5 GM", bbox=[101, 410, 367, 431], orig_bbox=[101, 410, 367, 431], confidence=0.98),
            OcrLine(text="PRBP", bbox=[377, 411, 415, 428], orig_bbox=[377, 411, 415, 428], confidence=0.97),
            OcrLine(text="VIAL", bbox=[433, 411, 469, 427], orig_bbox=[433, 411, 469, 427], confidence=0.98),
            OcrLine(text="CSDP26115", bbox=[492, 410, 560, 426], orig_bbox=[492, 410, 560, 426], confidence=0.99),
            OcrLine(text="08/2028", bbox=[591, 409, 643, 426], orig_bbox=[591, 409, 643, 426], confidence=0.99),
            OcrLine(text="190.10", bbox=[782, 405, 822, 421], orig_bbox=[782, 405, 822, 421], confidence=0.99),
            # Row 2
            OcrLine(text="FG000257 30042019 ACCUZON PLUS 750", bbox=[98, 495, 348, 516], orig_bbox=[98, 495, 348, 516], confidence=0.98),
            OcrLine(text="MPL", bbox=[379, 495, 412, 512], orig_bbox=[379, 495, 412, 512], confidence=0.99),
            OcrLine(text="VIAL", bbox=[433, 495, 469, 511], orig_bbox=[433, 495, 469, 511], confidence=0.99),
            OcrLine(text="18263921B", bbox=[494, 493, 562, 509], orig_bbox=[494, 493, 562, 509], confidence=0.99),
            OcrLine(text="07/2028", bbox=[591, 492, 643, 509], orig_bbox=[591, 492, 643, 509], confidence=0.99),
            OcrLine(text="99.28", bbox=[783, 489, 819, 507], orig_bbox=[783, 489, 819, 507], confidence=0.99),
        ],
    )
    rows = extract_table_rows_from_ocr(ocr)
    assert len(rows) == 2
    assert [r.item_name_raw for r in rows] == ["ACCUZON PLUS 1.5 GM", "ACCUZON PLUS 750"]
    assert [r.item_code_raw for r in rows] == ["FG000258", "FG000257"]
    assert [r.hsn_code_raw for r in rows] == ["30042019", "30042019"]
    assert [r.ptr_raw for r in rows] == ["190.10", "99.28"]

    items = [
        ExtractedMedicineRow(source_page=1, row_number=1, item_name="ACCUZON PLUS 1.5 GM", batch_number="CSDP26115", billing_rate="171.09", ptr=None),
        ExtractedMedicineRow(source_page=1, row_number=2, item_name="ACCUZON PLUS 750", batch_number="18263921B", billing_rate="89.35", ptr=None),
    ]
    assert reconcile_trade_prices(items, ocr) is True
    assert [it.ptr for it in items] == ["190.10", "99.28"]


def test_csv_export_strips_tax_percent_and_derives_footer_line_taxes_and_serials():
    from backend import csv_engine, db

    items = _macleods_clean_items()
    for it in items:
        it["cgst_rate"] = "2.50%"
        it["sgst_rate"] = "2.50%"
        it["igst_rate"] = "0.00%"
    headers = ["Item Serial no", "Item_Code", "CGST_Rate", "CGST_Amt", "IGST_Rate", "SGST_Rate", "SGST_Amt", "Net Amount"]
    tpl = {
        "headers": headers,
        "sample_row": [],
        "mapping": {h: db.DEFAULT_COLUMN_MAP[h.lower()] for h in headers},
    }
    header = {"taxable_total": "13395.72", "cgst_total": "334.89", "sgst_total": "334.89"}
    _, rows = csv_engine.build_rows_for_template(template=tpl, header=header, items=items)
    assert [r[0] for r in rows] == ["1", "2", "3", "4", "5", "6", "7"]
    assert all(r[2] == "2.50" and r[4] == "0.00" and r[5] == "2.50" for r in rows)
    assert [r[3] for r in rows] == ["51.33", "33.17", "30.83", "31.14", "123.21", "30.91", "34.30"]
    assert [r[6] for r in rows] == ["51.33", "33.17", "30.83", "31.14", "123.21", "30.91", "34.30"]
    # Printed row tax amounts must never be overwritten.
    items[0]["cgst_amount"] = "51.00"
    _, rows_printed = csv_engine.build_rows_for_template(template=tpl, header=header, items=items)
    assert [r[3] for r in rows_printed] == ["51.00", "", "", "", "", "", ""]


def test_duplicate_history_warning_uses_review_severity():
    _, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header={"supplier_name": "MACLEODS", "supplier_gstin": "27AAACM4100C1Z9", "invoice_number": "261402128415", "invoice_date": "30/12/2026", "buyer_name": "B"},
        pages=[{"id": "p1", "role": "invoice_page", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=_macleods_clean_items(),
        existing_invoice_match="grp_old",
    )
    dup = next(i for i in issues if i["code"] == "DUPLICATE_INVOICE_IN_HISTORY")
    assert dup["severity"] == "review"


def test_cell_rows_aligns_skewed_zuventus_names_vertically_not_by_leftmost_x():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.table_extractor import extract_table_rows_from_ocr

    ocr = OcrPageResult(
        engine="paddleocr-js", page_number=1, width=1600, height=1200,
        orig_width=1600, orig_height=1200, full_text="",
        lines=[
            OcrLine(text="Description of Goods", bbox=[159, 399, 340, 419], orig_bbox=[159, 399, 340, 419], confidence=0.99),
            OcrLine(text="Batch Number", bbox=[404, 401, 490, 425], orig_bbox=[404, 401, 490, 425], confidence=0.99),
            OcrLine(text="Expiry", bbox=[504, 407, 560, 425], orig_bbox=[504, 407, 560, 425], confidence=0.99),
            # Row 1 (skew: description sits 7.5px above expiry)
            OcrLine(text="AUGPEN LB 625 TABLETS 1X10 T", bbox=[91, 480, 320, 504], orig_bbox=[91, 480, 320, 504], confidence=0.99),
            OcrLine(text="Z05AF26138", bbox=[405, 489, 485, 508], orig_bbox=[405, 489, 485, 508], confidence=0.99),
            OcrLine(text="10.2028", bbox=[499, 489, 558, 510], orig_bbox=[499, 489, 558, 510], confidence=0.99),
            # Row 2 (slightly further left x0=89 — must NOT be stolen by Row 1)
            OcrLine(text="BEVON DROPS 1X15 ML", bbox=[89, 503, 290, 527], orig_bbox=[89, 503, 290, 527], confidence=0.99),
            OcrLine(text="Z06BE26033", bbox=[405, 512, 485, 531], orig_bbox=[405, 512, 485, 531], confidence=0.99),
            OcrLine(text="03.2028", bbox=[497, 512, 558, 533], orig_bbox=[497, 512, 558, 533], confidence=0.99),
        ],
    )
    rows = extract_table_rows_from_ocr(ocr)
    assert [r.item_name_raw for r in rows] == ["AUGPEN LB 625 TABLETS 1X10 T", "BEVON DROPS 1X15 ML"]
    assert [r.batch_number_raw for r in rows] == ["Z05AF26138", "Z06BE26033"]


def test_save_batch_backfills_blank_net_amount_from_verified_taxable_value(tmp_path: Path, monkeypatch):
    from backend import pipeline
    from backend.schemas import MedicineBatchResponse

    db_path = tmp_path / "zuventus_net.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.ensure_data_dirs()
    db.init_db()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_z', 'op', 'processing', ?, ?)", (now, now))
        conn.execute("INSERT INTO uploaded_photos (id, session_id, original_filename, content_type, file_size, sha256, width, height, original_path, enhanced_path, upload_order, doc_type, created_at) VALUES ('pht_z', 'ses_z', 'z.jpg', 'image/jpeg', 10, 'abc', 100, 100, '/tmp/z.jpg', '/tmp/z.jpg', 1, 'invoice_header', ?)", (now,))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_z', 'ses_z', 'Zuventus', 'processing', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, supplier_name, invoice_number, updated_at) VALUES ('grp_z', 'ZUVENTUS', 'ZIPU019140', ?)", (now,))
        conn.execute("INSERT INTO extraction_batches (id, group_id, batch_index, photo_ids_json, page_numbers_json, status) VALUES ('bat_z', 'grp_z', 0, '[\"pht_z\"]', '[1]', 'running')")
        parsed = MedicineBatchResponse.model_validate({
            "header": {"taxable_total": "1206.09", "cgst_total": "30.15", "sgst_total": "30.15", "invoice_total": "1266.39"},
            "items": [{
                "source_page": 1, "row_number": 1, "item_name": "AUGPEN HS SUSPENSION 1X30 ML",
                "billing_rate": "44.67", "paid_quantity": "30", "discount_amount": "134.01",
                "taxable_value": "1206.09", "cgst_amount": "30.15", "sgst_amount": "30.15", "net_amount": None,
            }],
        })
        pipeline._save_batch(
            conn,
            {"id": "bat_z", "group_id": "grp_z", "pages": [(1, {"id": "pht_z", "identity_json": "{}"})]},
            parsed,
            {"provider": "gemini", "model": "test", "prompt_tokens": 0, "completion_tokens": 0, "raw_json": {}},
        )
    grp = db.get_group_detail("grp_z")
    assert grp["items"][0]["net_amount"] == "1206.09"


def test_gemini_truncation_with_thinking_retries_once_without_thinking(monkeypatch):
    import json
    from types import SimpleNamespace
    from backend.ai_client import call_json_completion
    from backend.schemas import MedicineBatchResponse

    monkeypatch.setenv("GEMINI_REASONING_EFFORT", "medium")
    efforts = []

    class FakeCompletions:
        def create(self, **kwargs):
            efforts.append(kwargs.get("reasoning_effort"))
            if len(efforts) == 1:
                return SimpleNamespace(choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="{\"header\":"))], usage=None)
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps({"header": {}, "items": [], "warnings": []})))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    cfg = {"provider": "gemini", "model": "gemini-2.5-flash", "temperature": 0.1, "max_completion_tokens": 24576, "max_retries": 0}
    parsed, _ = call_json_completion(fake_client, cfg, system_prompt="s", user_content="u", schema_cls=MedicineBatchResponse)
    assert efforts == ["medium", "none"]
    assert parsed.items == []


def test_hbc_page_marker_and_header_label_separation():
    from backend.ocr.base import OcrLine, OcrPageResult
    from backend.ocr.field_extractor import extract_labeled_fields, extract_page_marker

    ocr = OcrPageResult(
        engine="paddleocr-js", page_number=1, width=1600, height=1200,
        orig_width=1600, orig_height=1200, full_text="",
        lines=[
            OcrLine(text="GST No.", bbox=[965, 110, 1020, 134], orig_bbox=[965, 110, 1020, 134], confidence=0.99),
            OcrLine(text=": 27AACCH1407M1ZN", bbox=[1011, 112, 1177, 139], orig_bbox=[1011, 112, 1177, 139], confidence=0.99),
            OcrLine(text="Bill To :", bbox=[43, 245, 98, 270], orig_bbox=[43, 245, 98, 270], confidence=0.99),
            OcrLine(text="Bill No.:", bbox=[981, 272, 1079, 301], orig_bbox=[981, 272, 1079, 301], confidence=0.99),
            OcrLine(text="004/26/S/7300", bbox=[1193, 275, 1376, 306], orig_bbox=[1193, 275, 1376, 306], confidence=0.99),
            OcrLine(text="GST NO. : 27AANFS0213N1ZZ", bbox=[395, 292, 566, 315], orig_bbox=[395, 292, 566, 315], confidence=0.99),
            OcrLine(text="DATE", bbox=[977, 301, 1021, 324], orig_bbox=[977, 301, 1021, 324], confidence=0.99),
            OcrLine(text="29-12-2026", bbox=[1061, 303, 1153, 326], orig_bbox=[1061, 303, 1153, 326], confidence=0.99),
            OcrLine(text="Round Off", bbox=[780, 973, 852, 1001], orig_bbox=[780, 973, 852, 1001], confidence=0.99),
            OcrLine(text="-0.10", bbox=[986, 971, 1028, 996], orig_bbox=[986, 971, 1028, 996], confidence=0.99),
            OcrLine(text="Invoice Total", bbox=[781, 996, 878, 1024], orig_bbox=[781, 996, 878, 1024], confidence=0.99),
            OcrLine(text="111855.00", bbox=[915, 994, 1022, 1021], orig_bbox=[915, 994, 1022, 1021], confidence=0.99),
            OcrLine(text="Page:2 of 2", bbox=[1166, 1051, 1255, 1074], orig_bbox=[1166, 1051, 1255, 1074], confidence=0.99),
        ],
    )
    assert extract_page_marker(ocr) == (2, 2)
    fields = extract_labeled_fields(ocr)
    assert fields["supplier_gstin"]["value"] == "27AACCH1407M1ZN"
    assert fields["buyer_gstin"]["value"] == "27AANFS0213N1ZZ"
    assert fields["invoice_number"]["value"] == "004/26/S/7300"
    assert fields["invoice_date"]["value"] == "29-12-2026"
    assert fields["round_off"]["value"] == "-0.10"


def test_hbc_reversed_upload_drops_section_subtotal_and_moves_hsn_out_of_material_code(tmp_path: Path, monkeypatch):
    from backend import pipeline
    from backend.grouping import group_photos_by_identity
    from backend.schemas import MedicineBatchResponse

    # Reversed upload where AI reported page_number=1 on both pages — tie-break by first_row_number puts 1..13 before 14..17.
    photos = [
        {"id": "p2", "upload_order": 1, "doc_type": "invoice_header", "identity": {"supplier_gstin": "27AACCH1407M1ZN", "invoice_number": "004/26/S/7300", "invoice_date": "29-12-2026", "page_number": 1, "total_pages": 2, "first_row_number": 14}},
        {"id": "p1", "upload_order": 2, "doc_type": "invoice_header", "identity": {"supplier_gstin": "27AACCH1407M1ZN", "invoice_number": "004/26/S/7300", "invoice_date": "29-12-2026", "page_number": 1, "total_pages": 2, "first_row_number": 1}},
    ]
    groups = group_photos_by_identity(photos)
    assert len(groups) == 1
    assert [p["id"] for p in groups[0]["photos"]] == ["p1", "p2"]

    db_path = tmp_path / "hbc_sub.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.ensure_data_dirs()
    db.init_db()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_h', 'op', 'processing', ?, ?)", (now, now))
        conn.execute("INSERT INTO uploaded_photos (id, session_id, original_filename, content_type, file_size, sha256, width, height, original_path, enhanced_path, upload_order, doc_type, created_at) VALUES ('pht_h', 'ses_h', 'h.jpg', 'image/jpeg', 10, 'abc', 100, 100, '/tmp/h.jpg', '/tmp/h.jpg', 1, 'invoice_header', ?)", (now,))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_h', 'ses_h', 'HBC', 'processing', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, supplier_name, invoice_number, updated_at) VALUES ('grp_h', 'HBC', '004/26/S/7300', ?)", (now,))
        conn.execute("INSERT INTO extraction_batches (id, group_id, batch_index, photo_ids_json, page_numbers_json, status) VALUES ('bat_h', 'grp_h', 0, '[\"pht_h\"]', '[2]', 'running')")
        parsed = MedicineBatchResponse.model_validate({
            "header": {"taxable_total": "20083.00", "cgst_total": "502.08", "sgst_total": "502.08", "invoice_total": "21087.16"},
            "items": [
                {"source_page": 2, "row_number": 14, "material_code": "30049099", "item_name": "VOLICURE TRIO 3/.03", "pack": "15 TAB", "manufacturer_name": "HBC HEA", "batch_number": "HT26590", "manufacturing_date": "09-26", "expiry_date": "08-28", "paid_quantity": "100", "mrp": "292.87", "ptr": "223.14", "billing_rate": "200.83", "taxable_value": "20083.00", "cgst_amount": "502.08", "sgst_amount": "502.08", "net_amount": "21087.16"},
                {"source_page": 2, "row_number": 14, "item_name": "VOLICURE TRIO 3/.03", "pack": "15 TAB", "paid_quantity": "290", "taxable_value": "39585.40", "cgst_amount": "989.65", "sgst_amount": "989.65", "net_amount": "41564.70"},
            ],
        })
        pipeline._save_batch(
            conn,
            {"id": "bat_h", "group_id": "grp_h", "pages": [(2, {"id": "pht_h", "identity_json": "{}"})]},
            parsed,
            {"provider": "gemini", "model": "test", "prompt_tokens": 0, "completion_tokens": 0, "raw_json": {}},
        )
    grp = db.get_group_detail("grp_h")
    assert len(grp["items"]) == 1
    assert grp["items"][0]["material_code"] is None
    assert grp["items"][0]["hsn_code"] == "30049099"
    assert grp["items"][0]["paid_quantity"] == "100"


def test_hsn_ocr_conflict_flagged_and_mfg_date_header_ignored(tmp_path: Path, monkeypatch):
    from backend import pipeline
    from backend.ocr.base import OcrLine, OcrPageResult, StructuredMedicineRow
    from backend.ocr.field_extractor import extract_labeled_fields

    ocr = OcrPageResult(
        engine="paddleocr-js", page_number=1, width=1000, height=1000,
        orig_width=1000, orig_height=1000, full_text="",
        lines=[
            OcrLine(text="MFG DATE", bbox=[100, 100, 180, 120], orig_bbox=[100, 100, 180, 120], confidence=0.99),
            OcrLine(text="01-01-2026", bbox=[200, 100, 290, 120], orig_bbox=[200, 100, 290, 120], confidence=0.99),
        ],
    )
    assert "invoice_date" not in extract_labeled_fields(ocr)

    db_path = tmp_path / "hsn_cmp.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.ensure_data_dirs()
    db.init_db()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_x', 'op', 'review', ?, ?)", (now, now))
        conn.execute("INSERT INTO uploaded_photos (id, session_id, original_filename, content_type, file_size, sha256, width, height, original_path, enhanced_path, upload_order, doc_type, created_at) VALUES ('pht_x', 'ses_x', 'x.jpg', 'image/jpeg', 10, 'abc', 1000, 1000, '/tmp/missing.jpg', '/tmp/missing.jpg', 1, 'invoice_header', ?)", (now,))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_x', 'ses_x', 'X', 'review', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, supplier_name, invoice_number, updated_at) VALUES ('grp_x', 'X', '004/26/S/7300', ?)", (now,))
        conn.execute("INSERT INTO invoice_pages (id, group_id, photo_id, page_order, printed_page_number, printed_total_pages, role) VALUES ('ipg_x', 'grp_x', 'pht_x', 1, 1, 1, 'invoice_page')")
        conn.execute("INSERT INTO medicine_items (id, group_id, source_photo_id, source_page, row_number, item_order, item_name, hsn_code, batch_number, paid_quantity, net_amount, row_status, updated_at) VALUES ('itm_x', 'grp_x', 'pht_x', 1, 16, 1, 'ELIPTIN - M - 15TAB', '30049099', 'HT26458', '10', '1949.02', 'verified', ?)", (now,))
        conn.execute("INSERT INTO ocr_cache (photo_id, engine, result_json, created_at) VALUES ('pht_x', 'paddleocr-js', ?, ?)", (db.json_dumps(ocr.to_dict()), now))

    monkeypatch.setattr("backend.ocr.extract_table_rows_from_ocr", lambda *_a, **_kw: [
        StructuredMedicineRow(source_page=1, row_number=16, item_name_raw="ELIPTIN - M - 15TAB", hsn_code_raw="30043990", batch_number_raw="HT26458", ocr_confidence=0.98)
    ])
    summary = pipeline.run_ocr_stage_for_group("grp_x")
    assert summary["row_conflicts"] == 1
    grp = db.get_group_detail("grp_x")
    assert any(i["code"] == "OCR_ROW_CONFLICT" and i["field"] == "hsn_code" and "30043990" in i["message"] for i in grp["issues"])


def test_reconcile_subtotal_folded_rows_repairs_broken_math_only(monkeypatch):
    from backend.ocr.base import OcrPageResult, StructuredMedicineRow
    from backend.ocr.table_extractor import reconcile_subtotal_folded_rows
    from backend.schemas import ExtractedMedicineRow

    folded = ExtractedMedicineRow(
        source_page=2, row_number=14, item_name="VOLICURE TRIO 3/.03", batch_number="HT26590",
        invoice_quantity="390", paid_quantity="390", billing_rate="200.83",
        discount_amount="200.83", taxable_value="59668.40",
        cgst_amount="1491.73", sgst_amount="1491.73", net_amount="62651.86",
    )
    valid_disc = ExtractedMedicineRow(
        source_page=1, row_number=1, item_name="ACCUZON PLUS 1.5 GM", batch_number="CSDP26115",
        invoice_quantity="60", paid_quantity="60", billing_rate="171.09",
        discount_percent="80", discount_amount="8212.32", taxable_value="2053.08", net_amount="2053.08",
    )
    monkeypatch.setattr("backend.ocr.table_extractor.extract_table_rows_from_ocr", lambda *_a, **_kw: [
        StructuredMedicineRow(
            source_page=2, row_number=14, batch_number_raw="HT26590",
            invoice_quantity_raw="100", billing_rate_raw="200.83",
            taxable_value_raw="20083.00", cgst_amount_raw="502.08", sgst_amount_raw="502.08", net_amount_raw="21087.16",
        ),
        StructuredMedicineRow(
            source_page=1, row_number=1, batch_number_raw="CSDP26115",
            invoice_quantity_raw="10", billing_rate_raw="171.09", taxable_value_raw="1710.90", net_amount_raw="1710.90",
        ),
    ])
    dummy = OcrPageResult(engine="paddleocr-js", page_number=2, width=100, height=100, orig_width=100, orig_height=100, full_text="")
    assert reconcile_subtotal_folded_rows([folded, valid_disc], dummy) is True
    assert folded.paid_quantity == "100"
    assert folded.discount_amount is None
    assert folded.taxable_value == "20083.00"
    assert folded.cgst_amount == "502.08"
    assert folded.sgst_amount == "502.08"
    assert folded.net_amount == "21087.16"
    assert folded.warnings
    # Valid discounted row must never be touched.
    assert valid_disc.paid_quantity == "60"
    assert valid_disc.taxable_value == "2053.08"


def test_save_batch_clears_net_rate_misplaced_in_discount_amount(tmp_path: Path, monkeypatch):
    from backend import pipeline
    from backend.schemas import MedicineBatchResponse

    db_path = tmp_path / "net_rate_disc.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.ensure_data_dirs()
    db.init_db()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_n', 'op', 'processing', ?, ?)", (now, now))
        conn.execute("INSERT INTO uploaded_photos (id, session_id, original_filename, content_type, file_size, sha256, width, height, original_path, enhanced_path, upload_order, doc_type, created_at) VALUES ('pht_n', 'ses_n', 'n.jpg', 'image/jpeg', 10, 'abc', 100, 100, '/tmp/n.jpg', '/tmp/n.jpg', 1, 'invoice_header', ?)", (now,))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_n', 'ses_n', 'N', 'processing', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, supplier_name, invoice_number, updated_at) VALUES ('grp_n', 'N', '004/26/S/7300', ?)", (now,))
        conn.execute("INSERT INTO extraction_batches (id, group_id, batch_index, photo_ids_json, page_numbers_json, status) VALUES ('bat_n', 'grp_n', 0, '[\"pht_n\"]', '[1]', 'running')")
        parsed = MedicineBatchResponse.model_validate({
            "header": {"taxable_total": "5808.00"},
            "items": [
                {"source_page": 1, "row_number": 1, "item_name": "LIPITAB ASP 10 CAPS", "paid_quantity": "200", "billing_rate": "29.04", "discount_amount": "29.04", "taxable_value": "5808.00", "net_amount": "6098.40"},
            ],
        })
        pipeline._save_batch(
            conn,
            {"id": "bat_n", "group_id": "grp_n", "pages": [(1, {"id": "pht_n", "identity_json": "{}"})]},
            parsed,
            {"provider": "gemini", "model": "test", "prompt_tokens": 0, "completion_tokens": 0, "raw_json": {}},
        )
    grp = db.get_group_detail("grp_n")
    assert grp["items"][0]["discount_amount"] is None

