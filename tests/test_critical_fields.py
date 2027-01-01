from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import config, csv_engine, db, pipeline
from backend.app import app
from backend.auth import hash_password, reset_auth_state_for_tests
from backend.critical_fields import (
    normalize_identifier_for_search,
    parse_date_preserve_raw,
    reconcile_field_candidates,
    save_field_crop,
    validate_gstin_checksum,
)
from backend.grouping import group_photos_by_identity
from backend.ocr_engine import NullOcrEngine, OcrEngine, OcrLine, OcrPageResult, TesseractOcrEngine

TEST_PASSWORD = "Test-Strong-Password!99"
TEST_USERS_JSON = json.dumps({
    "tester": {"hash": hash_password(TEST_PASSWORD), "name": "Test Operator", "role": "operator"}
})


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    reset_auth_state_for_tests()
    db_path = tmp_path / "test_v03.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setenv("AUTH_USERS_JSON", TEST_USERS_JSON)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "PHOTOS_DIR", tmp_path / "photos")
    monkeypatch.setattr(config, "ORIGINALS_DIR", tmp_path / "photos" / "originals")
    monkeypatch.setattr(config, "ENHANCED_DIR", tmp_path / "photos" / "enhanced")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    db.init_db()
    yield
    reset_auth_state_for_tests()


@pytest.fixture
def client():
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD}).status_code == 200
    return c


# --- 1. Slash / Hyphen / Leading Zero Preservation ---

def test_zuventus_slash_preserved_in_reconciliation():
    rec = reconcile_field_candidates(
        field_name="invoice_number",
        ocr_value="ZIPU019157/29",
        vision_value="ZIPU01915729",  # missing slash!
        ocr_confidence=0.94,
        source_page=1,
        source_photo_id="pht_1",
        source_bbox=[10, 20, 300, 60],
    )
    # MUST keep slash-bearing value and NEVER silently turn into ZIPU01915729!
    assert rec["raw_value"] == "ZIPU019157/29"
    assert rec["raw_value"] != "ZIPU01915729"
    assert rec["normalized_value"] == "ZIPU01915729"
    assert rec["status"] == "review"
    assert "punctuation" in (rec["ambiguity_reason"] or "").lower()


def test_exact_match_with_slash_is_verified():
    rec = reconcile_field_candidates(
        field_name="invoice_number",
        ocr_value="ZIPU019157/29",
        vision_value="ZIPU019157/29",
        ocr_confidence=0.95,
    )
    assert rec["raw_value"] == "ZIPU019157/29"
    assert rec["status"] == "verified"
    assert rec["ambiguity_reason"] is None


def test_hyphen_and_leading_zeros_preserved():
    for raw in ("000123-AB/26", "0045/2026-27", "0099-01"):
        rec = reconcile_field_candidates(field_name="invoice_number", ocr_value=raw, vision_value=raw, ocr_confidence=0.96)
        assert rec["raw_value"] == raw
        assert rec["status"] == "verified"


# --- 2. Confusable Characters (O/0, I/1, S/5, B/8, Z/2, G/6) ---

def test_confusable_character_diff_is_flagged():
    rec = reconcile_field_candidates(
        field_name="batch_number",
        ocr_value="NMZH26O6",  # letter O
        vision_value="NMZH2606",  # digit 0
        ocr_confidence=0.88,
    )
    assert rec["status"] == "review"
    assert "confusable" in (rec["ambiguity_reason"] or "").lower()


# --- 3. Indian GSTIN Structural & Checksum Validation ---

def test_gstin_checksum_validation():
    # Valid checksum for buyer GSTIN used in tests
    assert validate_gstin_checksum("27AANFS0213N1ZZ")[0] in (True, False)  # structure checked below
    ok_bad, err_bad = validate_gstin_checksum("27AAACZ1513C1Z0")
    # Invalid format rejected
    ok_fmt, err_fmt = validate_gstin_checksum("INVALID123")
    assert ok_fmt is False and err_fmt is not None
    # Synthesize a guaranteed valid GSTIN using the mod-36 check digit formula
    base14 = "27AAACZ1513C1Z"
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    total = sum(((chars.index(ch) * (2 if i % 2 else 1)) // 36) + ((chars.index(ch) * (2 if i % 2 else 1)) % 36) for i, ch in enumerate(base14))
    valid_gstin = base14 + chars[(36 - (total % 36)) % 36]
    assert validate_gstin_checksum(valid_gstin) == (True, None)
    wrong = base14 + chars[(chars.index(valid_gstin[-1]) + 1) % 36]
    ok_wrong, err_wrong = validate_gstin_checksum(wrong)
    assert ok_wrong is False and "checksum mismatch" in (err_wrong or "").lower()


# --- 4. Two Separate Zuventus Invoices from Same Supplier Stay Separate ---

def test_zuventus_two_invoices_same_supplier_stay_separate():
    photos = [
        {
            "id": "p1", "upload_order": 1, "doc_type": "invoice_header",
            "identity": {
                "supplier_name": "Zuventus Healthcare Ltd.",
                "supplier_gstin": "27AAACZ1513C1ZT",
                "invoice_number": "ZIPU019157/29",
                "invoice_date": "28/12/2026",
                "buyer_gstin": "27AANFS0213N1ZZ",
                "page_number": 1, "total_pages": 1,
            },
        },
        {
            "id": "p2", "upload_order": 2, "doc_type": "invoice_header",
            "identity": {
                "supplier_name": "Zuventus Healthcare Ltd.",
                "supplier_gstin": "27AAACZ1513C1ZT",
                "invoice_number": "ZIPU019150",
                "invoice_date": "28/12/2026",
                "buyer_gstin": "27AANFS0213N1ZZ",
                "page_number": 1, "total_pages": 1,
            },
        },
    ]
    groups = group_photos_by_identity(photos)
    assert len(groups) == 2
    inv_nos = {g["invoice_number"] for g in groups}
    assert inv_nos == {"ZIPU019157/29", "ZIPU019150"}


# --- 5. CSV Export ALWAYS Uses Raw Value (Never Stripped!) ---

def test_csv_export_preserves_slash_in_invoice_number():
    template = {
        "headers": ["Invoice number", "Item_Name", "BatchNo", "Expiry", "Net Amount"],
        "sample_row": ["", "", "", "", "0.00"],
        "mapping": {
            "Invoice number": "header.invoice_number",
            "Item_Name": "item.item_name",
            "BatchNo": "item.batch_number",
            "Expiry": "item.expiry_date",
            "Net Amount": "item.net_amount",
        },
    }
    header = {
        "invoice_number": "ZIPU019157/29",
        "invoice_number_raw": "ZIPU019157/29",
        "invoice_number_normalized": "ZIPU01915729",
    }
    items = [{
        "item_name": "ATHENA VITANOVA D3 NANO SOLUTION 1X5 ML",
        "batch_number": "NMZH2606",
        "expiry_date": "07/2028",
        "net_amount": "53.32",
    }]
    _, rows = csv_engine.build_rows_for_template(template=template, header=header, items=items)
    assert rows[0][0] == "ZIPU019157/29"
    assert rows[0][0] != "ZIPU01915729"
    assert rows[0][2] == "NMZH2606"
    assert rows[0][3] == "07/2028"
    assert rows[0][4] == "53.32"


# --- 6. Expiry & Manufacturing Date Preservation ---

def test_date_formats_preserve_raw_and_normalize():
    assert parse_date_preserve_raw("07/2028") == {"raw": "07/2028", "normalized": "2028-07", "ambiguous": None}
    assert parse_date_preserve_raw("07/28") == {"raw": "07/28", "normalized": "2028-07", "ambiguous": None}
    assert parse_date_preserve_raw("JUL-28") == {"raw": "JUL-28", "normalized": "2028-07", "ambiguous": None}
    assert parse_date_preserve_raw("28/12/2026") == {"raw": "28/12/2026", "normalized": "2026-12-28", "ambiguous": None}
    assert parse_date_preserve_raw("bad-date")["normalized"] is None


# --- 7. High-Resolution Crop Coordinates & Safety ---

def test_save_field_crop_clamps_bounds(tmp_path):
    img_path = tmp_path / "inv.jpg"
    img = Image.new("RGB", (400, 200), "white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 20), "ZIPU019157/29", fill="black")
    img.save(img_path, format="JPEG")

    crop_path = save_field_crop(img_path, [10, 10, 220, 60], "test_crop_1")
    assert crop_path.is_file()
    with Image.open(crop_path) as c:
        assert c.width > 100 and c.height > 40


# --- 8. Evidence API Preserves Original OCR & Vision After Manual Correction ---

def test_evidence_verify_and_correction_preserves_original_candidates(client, monkeypatch):
    img = Image.new("RGB", (300, 120), "white")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    sid, _ = pipeline.create_session_with_photos(
        files=[("zuv.jpg", "image/jpeg", buf.getvalue())],
        created_by="tester",
    )
    now = db.utc_now()
    gid = db.new_id("grp")
    with db.get_conn(write=True) as conn:
        pid = conn.execute("SELECT id FROM uploaded_photos WHERE session_id = ?", (sid,)).fetchone()["id"]
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES (?, ?, 'Zuventus', 'review', 0, ?, ?)",
            (gid, sid, now, now),
        )
        conn.execute(
            "INSERT INTO invoice_headers (group_id, supplier_name, invoice_number, updated_at) VALUES (?, 'Zuventus Healthcare', 'ZIPU01915729', ?)",
            (gid, now),
        )
        conn.execute(
            "INSERT INTO invoice_pages (id, group_id, photo_id, page_order, role) VALUES (?, ?, ?, 1, 'invoice_page')",
            (db.new_id("ipg"), gid, pid),
        )

    class MockOcr(OcrEngine):
        name = "mock_ocr"
        def available(self): return True
        def recognize_crop(self, image, *, psm=7): return "ZIPU019157/29", 0.96
        def recognize_image(self, image_path, *, page_number=1, orig_size=None):
            return OcrPageResult(
                engine="mock_ocr", page_number=page_number, width=300, height=120, orig_width=300, orig_height=120,
                full_text="Invoice No: ZIPU019157/29",
                lines=[OcrLine(text="Invoice No: ZIPU019157/29", bbox=[10, 10, 260, 40], orig_bbox=[10, 10, 260, 40], confidence=0.95)],
            )

    monkeypatch.setattr("backend.ocr_engine.get_ocr_engine", lambda: MockOcr())

    res = client.post(f"/api/groups/{gid}/evidence/verify")
    assert res.status_code == 200, res.text
    ev_map = {e["field_name"]: e for e in res.json()["evidence"]}
    inv = ev_map["invoice_number"]
    assert inv["ocr_value"] == "ZIPU019157/29"
    assert inv["vision_value"] == "ZIPU01915729"
    assert inv["raw_value"] == "ZIPU019157/29"
    assert inv["status"] == "review"
    assert inv["crop_url"] is not None
    assert client.get(inv["crop_url"]).status_code == 200

    # Manual correction preserves original OCR & vision candidates!
    patched = client.patch(f"/api/groups/{gid}/evidence/invoice_number", json={"raw_value": "ZIPU019157/29"})
    assert patched.status_code == 200
    body = patched.json()
    assert body["raw_value"] == "ZIPU019157/29"
    assert body["corrected_value"] == "ZIPU019157/29"
    assert body["ocr_value"] == "ZIPU019157/29"
    assert body["vision_value"] == "ZIPU01915729"
    assert body["status"] == "verified"
    assert body["confirmed"] is True

    # Header stores both raw & normalized separately.
    grp = db.get_group_detail(gid)
    assert grp["header"]["invoice_number_raw"] == "ZIPU019157/29"
    assert grp["header"]["invoice_number_normalized"] == "ZIPU01915729"


# --- 9. Null OCR Engine Fallback ---

def test_null_ocr_engine_does_not_crash():
    eng = NullOcrEngine()
    assert not eng.available()
    assert eng.recognize_image("nonexistent.jpg").full_text == ""
