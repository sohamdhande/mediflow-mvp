from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend import app as app_mod
from backend import auth, config, db
from backend.validation import validate_group


def _macleods_clean_items() -> list[dict]:
    return [
        {"id": "i1", "item_name": "ACCUZON PLUS 1.5 GM", "hsn_code": "30042019", "material_code": "FG101", "manufacturer_name": "MACLEODS", "batch_number": "CSDP26115", "expiry_date": "DEC-27", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "2053.08", "net_amount": "2053.08", "source_page": 1, "row_number": 1},
        {"id": "i2", "item_name": "ACCUZON PLUS 375", "hsn_code": "30042019", "material_code": "FG102", "manufacturer_name": "MACLEODS", "batch_number": "18260234A", "expiry_date": "DEC-27", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1326.87", "net_amount": "1326.87", "source_page": 1, "row_number": 2},
        {"id": "i3", "item_name": "ACCUZON PLUS 750", "hsn_code": "30042019", "material_code": "FG103", "manufacturer_name": "MACLEODS", "batch_number": "18263921B", "expiry_date": "JUL-28", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1233.03", "net_amount": "1233.03", "source_page": 1, "row_number": 3},
        {"id": "i4", "item_name": "BIONECT", "hsn_code": "30049099", "material_code": "FG104", "manufacturer_name": "MACLEODS", "batch_number": "18264203A", "expiry_date": "AUG-29", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1245.79", "net_amount": "1245.79", "source_page": 1, "row_number": 4},
        {"id": "i5", "item_name": "MACPRED 125", "hsn_code": "30043200", "material_code": "FG105", "manufacturer_name": "MACLEODS", "batch_number": "MFDF03", "expiry_date": "DEC-27", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "4928.40", "net_amount": "4928.40", "source_page": 1, "row_number": 5},
        {"id": "i6", "item_name": "MACTAX 1 GM", "hsn_code": "30042019", "material_code": "FG106", "manufacturer_name": "MACLEODS", "batch_number": "18264953A", "expiry_date": "DEC-27", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1236.48", "net_amount": "1236.48", "source_page": 1, "row_number": 6},
        {"id": "i7", "item_name": "ZONAMAX ES", "hsn_code": "30042019", "material_code": "FG107", "manufacturer_name": "MACLEODS", "batch_number": "18264580A", "expiry_date": "DEC-27", "paid_quantity": "10", "cgst_rate": "2.5", "sgst_rate": "2.5", "taxable_value": "1372.07", "net_amount": "1372.07", "source_page": 1, "row_number": 7},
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

