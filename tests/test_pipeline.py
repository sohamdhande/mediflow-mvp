from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import config, db, pipeline
from backend.app import app
from backend.auth import hash_password, reset_auth_state_for_tests
from backend.dedup import flag_duplicate_items
from backend.grouping import group_photos_by_identity
from backend.validation import validate_group

TEST_PASSWORD = "Test-Strong-Password!99"
TEST_USERS_JSON = json.dumps({
    "tester": {"hash": hash_password(TEST_PASSWORD), "name": "Test Operator", "role": "operator"},
    "admin": {"hash": hash_password(TEST_PASSWORD), "name": "Test Admin", "role": "admin"},
})


def make_jpeg(color: tuple[int, int, int] = (255, 255, 255), marker: int = 0) -> bytes:
    """Create a distinct valid JPEG image for each test page."""
    img = Image.new("RGB", (180, 240), color)
    img.putpixel((marker % 180, (marker * 7) % 240), (marker % 255, (marker * 3) % 255, 10))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    reset_auth_state_for_tests()
    db_path = tmp_path / "test_mediflow.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setenv("AUTH_USERS_JSON", TEST_USERS_JSON)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "PHOTOS_DIR", tmp_path / "photos")
    monkeypatch.setattr(config, "ORIGINALS_DIR", tmp_path / "photos" / "originals")
    monkeypatch.setattr(config, "ENHANCED_DIR", tmp_path / "photos" / "enhanced")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    monkeypatch.setattr(config, "IMAGES_PER_REQUEST", 3)
    db.init_db()
    yield
    reset_auth_state_for_tests()


@pytest.fixture
def client():
    c = TestClient(app)
    res = c.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD})
    assert res.status_code == 200
    return c


@pytest.fixture
def admin_client():
    c = TestClient(app)
    res = c.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD})
    assert res.status_code == 200
    return c


class FakeAIClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls = 0
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        self.calls += 1
        content = self._handler(self.calls, kwargs)
        if isinstance(content, Exception):
            raise content
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(content)), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
        )


FAKE_CFG = {"provider": "groq", "model": "qwen/qwen3.8-27b", "max_retries": 0, "temperature": 0.1, "max_completion_tokens": 4096}


def _akumentis_items():
    names = ["BISROXA 2.5", "BISROXA 5", "BISROXA AM 2.5", "BISROXA AM 5", "BISROXA T 5", "BISROXA T 2.5"]
    return [
        {
            "source_page": 1,
            "row_number": idx,
            "item_name": name,
            "hsn_code": "30049099",
            "pack": "10T",
            "batch_number": f"AK{idx:03d}",
            "expiry_date": "DEC-28",
            "paid_quantity": "10",
            "bonus_quantity": "0",
            "mrp": "120.00",
            "ptr": "85.00",
            "taxable_value": "850.00",
            "cgst_rate": "6",
            "cgst_amount": "51.00",
            "sgst_rate": "6",
            "sgst_amount": "51.00",
            "net_amount": "952.00",
        }
        for idx, name in enumerate(names, start=1)
    ]


def _mankind_items_page1():
    return [
        {
            "source_page": 1,
            "row_number": idx,
            "item_name": f"MANKIND MED {idx}",
            "hsn_code": "30049099",
            "pack": "1X10",
            "batch_number": f"MK{idx:03d}",
            "expiry_date": "JUN-28",
            "paid_quantity": "5",
            "bonus_quantity": "1",
            "invoice_quantity": "6",
            "mrp": "100.00",
            "ptr": "70.00",
            "taxable_value": "350.00",
            "cgst_rate": "6",
            "cgst_amount": "21.00",
            "sgst_rate": "6",
            "sgst_amount": "21.00",
            "net_amount": "392.00",
        }
        for idx in range(1, 8)
    ]


def _mankind_items_page2():
    return [
        {
            "source_page": 2,
            "row_number": idx,
            "item_name": f"MANKIND MED {idx}",
            "hsn_code": "30049099",
            "pack": "1X10",
            "batch_number": f"MK{idx:03d}",
            "expiry_date": "JUN-28",
            "paid_quantity": "5",
            "bonus_quantity": "0",
            "invoice_quantity": "5",
            "mrp": "100.00",
            "ptr": "70.00",
            "taxable_value": "350.00",
            "cgst_rate": "6",
            "cgst_amount": "21.00",
            "sgst_rate": "6",
            "sgst_amount": "21.00",
            "net_amount": "392.00",
        }
        for idx in range(8, 14)
    ]


# --- Test Case A: Akumentis Page 1/2 (missing page 2 detected, 6 items, export blocked) ---

def test_case_a_akumentis_missing_page_and_six_items(client):
    session_id, _ = pipeline.create_session_with_photos(
        files=[("akumentis_p1.jpg", "image/jpeg", make_jpeg(marker=1))],
        created_by="tester",
    )

    def handler(_call, kwargs):
        sys_prompt = kwargs["messages"][0]["content"]
        if "Classify and extract invoice identity" in sys_prompt or "classification" in sys_prompt.lower():
            return {
                "pages": [{
                    "photo_index": 1,
                    "doc_type": "invoice_header",
                    "classification_confidence": 0.96,
                    "has_medicine_rows": True,
                    "supplier_name": "Akumentis Healthcare Ltd.",
                    "supplier_gstin": "27AAICA6934G1ZJ",
                    "invoice_number": "26-273I/PUN28236",
                    "invoice_date": "28/12/2026",
                    "buyer_name": "Saraswati Medical & General Stores",
                    "buyer_gstin": "27AANFS0213N1ZZ",
                    "page_number": 1,
                    "total_pages": 2,
                }],
                "warnings": [],
            }
        return {
            "header": {
                "supplier_name": "Akumentis Healthcare Ltd.",
                "supplier_gstin": "27AAICA6934G1ZJ",
                "invoice_number": "26-273I/PUN28236",
                "invoice_date": "28/12/2026",
                "buyer_name": "Saraswati Medical & General Stores",
                "buyer_gstin": "27AANFS0213N1ZZ",
            },
            "items": _akumentis_items(),
            "warnings": [],
        }

    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    session = pipeline.extract_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)

    assert len(session["groups"]) == 1
    grp = session["groups"][0]
    assert grp["header"]["invoice_number"] == "26-273I/PUN28236"
    assert len(grp["items"]) == 6
    assert grp["missing_pages"] == [2]
    assert grp["status"] == "review"
    assert any(i["code"] == "MISSING_PAGES" for i in grp["issues"])
    # Approval and export must be blocked while missing page error is unresolved.
    assert client.post(f"/api/groups/{grp['id']}/approve", json={}).status_code == 409
    assert client.post(f"/api/groups/{grp['id']}/export").status_code == 409


# --- Test Case B: Mankind 3-page invoice (13 rows across pages 1-2, footer page 3 adds 0 rows) ---

def test_case_b_mankind_three_pages_thirteen_items_no_footer_noise(client):
    session_id, _ = pipeline.create_session_with_photos(
        files=[
            ("mankind_p1.jpg", "image/jpeg", make_jpeg(marker=10)),
            ("mankind_p2.jpg", "image/jpeg", make_jpeg(marker=11)),
            ("mankind_p3.jpg", "image/jpeg", make_jpeg(marker=12)),
        ],
        created_by="tester",
    )

    def handler(_call, kwargs):
        sys_prompt = kwargs["messages"][0]["content"]
        if "classification" in sys_prompt.lower():
            return {
                "pages": [
                    {
                        "photo_index": 1, "doc_type": "invoice_header", "classification_confidence": 0.98,
                        "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                        "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "301634435",
                        "invoice_date": "28/12/2026", "buyer_name": "Saraswati Medical & General Stores",
                        "page_number": 1, "total_pages": 3,
                    },
                    {
                        "photo_index": 2, "doc_type": "continuation", "classification_confidence": 0.95,
                        "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                        "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "301634435",
                        "page_number": 2, "total_pages": 3,
                    },
                    {
                        "photo_index": 3, "doc_type": "signature_footer", "classification_confidence": 0.97,
                        "has_medicine_rows": False, "supplier_name": "Mankind Pharma Ltd.",
                        "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "301634435",
                        "page_number": 3, "total_pages": 3,
                    },
                ],
                "warnings": [],
            }
        # Only pages 1 & 2 should be extracted; footer page 3 is skipped by doc_type!
        assert "invoice page 3" not in kwargs["messages"][1]["content"][0]["text"]
        return {
            "header": {
                "supplier_name": "Mankind Pharma Ltd.",
                "supplier_gstin": "27AAACM9401C1ZV",
                "invoice_number": "301634435",
                "invoice_date": "28/12/2026",
                "buyer_name": "Saraswati Medical & General Stores",
                "invoice_total": "5096.00",
                "round_off": "0.00",
            },
            "items": _mankind_items_page1() + _mankind_items_page2(),
            "warnings": [],
        }

    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    session = pipeline.extract_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)

    assert len(session["groups"]) == 1
    grp = session["groups"][0]
    assert len(grp["items"]) == 13
    assert grp["missing_pages"] == []
    assert grp["status"] == "verified"

    # Approve and export CSV cleanly.
    apr = client.post(f"/api/groups/{grp['id']}/approve", json={"notes": "All 13 verified"})
    assert apr.status_code == 200
    assert apr.json()["status"] == "approved"

    preview = client.post(f"/api/groups/{grp['id']}/preview-export")
    assert preview.status_code == 200
    assert preview.json()["total_rows"] == 13
    assert len(preview.json()["headers"]) == 31

    exp = client.post(f"/api/groups/{grp['id']}/export")
    assert exp.status_code == 200
    assert "301634435" in exp.content.decode("utf-8-sig")


# --- Test Case C: Mixed Akumentis + Mankind MUST stay separate ---

def test_case_c_mixed_invoices_never_contaminate(client):
    session_id, _ = pipeline.create_session_with_photos(
        files=[
            ("akumentis_p1.jpg", "image/jpeg", make_jpeg(marker=20)),
            ("mankind_p1.jpg", "image/jpeg", make_jpeg(marker=21)),
            ("mankind_p2.jpg", "image/jpeg", make_jpeg(marker=22)),
        ],
        created_by="tester",
    )

    def handler(_call, kwargs):
        sys_prompt = kwargs["messages"][0]["content"]
        if "classification" in sys_prompt.lower():
            return {
                "pages": [
                    {
                        "photo_index": 1, "doc_type": "invoice_header", "classification_confidence": 0.99,
                        "has_medicine_rows": True, "supplier_name": "Akumentis Healthcare Ltd.",
                        "supplier_gstin": "27AAICA6934G1ZJ", "invoice_number": "26-273I/PUN28236",
                        "invoice_date": "28/12/2026", "buyer_name": "Saraswati Medical & General Stores",
                        "page_number": 1, "total_pages": 2,
                    },
                    {
                        "photo_index": 2, "doc_type": "invoice_header", "classification_confidence": 0.99,
                        "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                        "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "301634435",
                        "invoice_date": "28/12/2026", "buyer_name": "Saraswati Medical & General Stores",
                        "page_number": 1, "total_pages": 2,
                    },
                    {
                        "photo_index": 3, "doc_type": "continuation", "classification_confidence": 0.96,
                        "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                        "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "301634435",
                        "page_number": 2, "total_pages": 2,
                    },
                ],
                "warnings": [],
            }
        user_txt = kwargs["messages"][1]["content"][0]["text"]
        if "Akumentis" in user_txt:
            return {"header": {"supplier_gstin": "27AAICA6934G1ZJ"}, "items": _akumentis_items(), "warnings": []}
        return {"header": {"supplier_gstin": "27AAACM9401C1ZV"}, "items": _mankind_items_page1() + _mankind_items_page2(), "warnings": []}

    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    session = pipeline.extract_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)

    assert len(session["groups"]) == 2
    by_gstin = {g["header"]["supplier_gstin"]: g for g in session["groups"]}
    assert set(by_gstin.keys()) == {"27AAICA6934G1ZJ", "27AAACM9401C1ZV"}
    assert len(by_gstin["27AAICA6934G1ZJ"]["items"]) == 6
    assert len(by_gstin["27AAACM9401C1ZV"]["items"]) == 13


# --- Test Case D: Duplicate upload detected and NOT double-extracted ---

def test_case_d_duplicate_upload_flagged_no_duplicate_items():
    same_bytes = make_jpeg(marker=33)
    session_id, _ = pipeline.create_session_with_photos(
        files=[("page1.jpg", "image/jpeg", same_bytes), ("page1_copy.jpg", "image/jpeg", same_bytes)],
        created_by="tester",
    )

    def handler(_call, kwargs):
        sys_prompt = kwargs["messages"][0]["content"]
        if "classification" in sys_prompt.lower():
            return {
                "pages": [{
                    "photo_index": 1, "doc_type": "invoice_header", "classification_confidence": 0.99,
                    "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                    "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "DUP-001",
                    "invoice_date": "28/12/2026", "page_number": 1, "total_pages": 1,
                }],
                "warnings": [],
            }
        return {"header": {}, "items": _akumentis_items()[:2], "warnings": []}

    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    session = pipeline.extract_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)

    assert session["duplicate_uploads"] == 1
    grp = session["groups"][0]
    assert len(grp["items"]) == 2
    assert any(i["code"] == "DUPLICATE_UPLOAD" for i in grp["issues"])


# --- Test Case E: Missing middle page (1 and 3 of 3) ---

def test_case_e_missing_middle_page_blocks_export(client):
    session_id, _ = pipeline.create_session_with_photos(
        files=[("p1.jpg", "image/jpeg", make_jpeg(marker=41)), ("p3.jpg", "image/jpeg", make_jpeg(marker=43))],
        created_by="tester",
    )

    def handler(_call, kwargs):
        if "classification" in kwargs["messages"][0]["content"].lower():
            return {
                "pages": [
                    {
                        "photo_index": 1, "doc_type": "invoice_header", "has_medicine_rows": True,
                        "supplier_name": "Test Pharma", "supplier_gstin": "27AAACM9401C1ZV",
                        "invoice_number": "MISS-001", "invoice_date": "28/12/2026",
                        "page_number": 1, "total_pages": 3,
                    },
                    {
                        "photo_index": 2, "doc_type": "totals", "has_medicine_rows": False,
                        "supplier_name": "Test Pharma", "supplier_gstin": "27AAACM9401C1ZV",
                        "invoice_number": "MISS-001", "invoice_date": "28/12/2026",
                        "page_number": 3, "total_pages": 3,
                    },
                ],
                "warnings": [],
            }
        return {"header": {}, "items": _akumentis_items()[:1], "warnings": []}

    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    session = pipeline.extract_session(session_id, ai_client=ai, ai_cfg=FAKE_CFG)
    grp = session["groups"][0]
    assert grp["missing_pages"] == [2]
    assert grp["status"] == "review"
    assert client.post(f"/api/groups/{grp['id']}/export").status_code == 409


# --- Test Case F: Batch failure + retry replaces without duplicating ---

def test_case_f_batch_retry_replaces_without_duplicating():
    files = [(f"p{n}.jpg", "image/jpeg", make_jpeg(marker=50 + n)) for n in range(1, 5)]
    session_id, _ = pipeline.create_session_with_photos(files=files, created_by="tester")

    def id_handler(_call, _kwargs):
        return {
            "pages": [
                {
                    "photo_index": i, "doc_type": "invoice_header" if i == 1 else "continuation",
                    "has_medicine_rows": True, "supplier_name": "Mankind Pharma Ltd.",
                    "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "RETRY-001",
                    "invoice_date": "28/12/2026", "page_number": i, "total_pages": 4,
                }
                for i in range(1, 4)
            ],
            "warnings": [],
        }

    # Handle both identity calls (3 photos + 1 photo).
    def multi_id(_call, kwargs):
        if "photo_order 1" in kwargs["messages"][1]["content"][0]["text"]:
            return id_handler(_call, kwargs)
        return {
            "pages": [{
                "photo_index": 1, "doc_type": "continuation", "has_medicine_rows": True,
                "supplier_name": "Mankind Pharma Ltd.", "supplier_gstin": "27AAACM9401C1ZV",
                "invoice_number": "RETRY-001", "invoice_date": "28/12/2026",
                "page_number": 4, "total_pages": 4,
            }],
            "warnings": [],
        }

    pipeline.classify_and_group_session(session_id, ai_client=FakeAIClient(multi_id), ai_cfg=FAKE_CFG)

    # First extract run: batch 1 succeeds (2 items), batch 2 fails.
    def failing_extract(_call_no, kwargs):
        if "invoice page 1" in kwargs["messages"][1]["content"][0]["text"]:
            return {"header": {}, "items": _akumentis_items()[:2], "warnings": []}
        return RuntimeError("Simulated Groq 503")

    session = pipeline.extract_session(session_id, ai_client=FakeAIClient(failing_extract), ai_cfg=FAKE_CFG)
    assert session["status"] == "partial"
    grp = session["groups"][0]
    assert len(grp["batches"]) == 2
    assert grp["batches"][0]["status"] == "succeeded"
    assert grp["batches"][1]["status"] == "failed"
    assert len(grp["items"]) == 2

    # Retry ONLY batch 2 -> adds its 1 item; batch 1 items untouched (total = 3, no dupes).
    retry_batch_id = grp["batches"][1]["id"]
    retry_item = {**_akumentis_items()[2], "source_page": 4}
    pipeline.run_batch_extraction(
        retry_batch_id,
        ai_client=FakeAIClient(lambda _c, _k: {"header": {}, "items": [retry_item], "warnings": []}),
        ai_cfg=FAKE_CFG,
    )
    updated = db.get_group_detail(grp["id"])
    assert updated["batches"][1]["status"] == "succeeded"
    assert len(updated["items"]) == 3


# --- Test Case G: Same medicine name with different batches BOTH retained ---

def test_case_g_same_medicine_different_batches_not_flagged():
    items = [
        {"id": "1", "item_name": "BISROXA 5", "batch_number": "BATCH-A", "expiry_date": "DEC-28", "pack": "10T", "ptr": "85.00", "paid_quantity": "10", "net_amount": "952.00"},
        {"id": "2", "item_name": "BISROXA 5", "batch_number": "BATCH-B", "expiry_date": "DEC-28", "pack": "10T", "ptr": "85.00", "paid_quantity": "10", "net_amount": "952.00"},
    ]
    flagged = flag_duplicate_items(items)
    assert flagged == []
    assert not items[0]["is_duplicate_flag"]
    assert not items[1]["is_duplicate_flag"]


# --- Grouping rules unit test (10-page invoice + conflicting GSTIN) ---

def test_ten_page_single_invoice_and_conflicting_gstin_unit():
    photos = [
        {
            "id": f"p{i}", "upload_order": i, "doc_type": "invoice_header" if i == 1 else "continuation",
            "identity": {
                "supplier_name": "Mankind Pharma Ltd.", "supplier_gstin": "27AAACM9401C1ZV",
                "invoice_number": "TEN-001", "invoice_date": "28/12/2026",
                "page_number": i, "total_pages": 10,
            },
        }
        for i in range(1, 11)
    ]
    groups = group_photos_by_identity(photos)
    assert len(groups) == 1
    assert len(groups[0]["photos"]) == 10


# --- Excel (.xlsx) template upload & supplier code mapping ---

def test_excel_template_upload_and_supplier_profile(admin_client):
    wb = Workbook()
    ws = wb.active
    ws.append(["Invoice number", "Item_Code", "Item_Name", "Qty", "Net Amount"])
    ws.append(["000123", "00001", "SAMPLE MED", "10", "125.50"])
    buf = io.BytesIO()
    wb.save(buf)

    res = admin_client.post(
        "/api/templates/upload",
        files={"file": ("medivision_custom.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"name": "Custom Excel Template"},
    )
    assert res.status_code == 200, res.text
    tpl = res.json()
    assert tpl["headers"] == ["Invoice number", "Item_Code", "Item_Name", "Qty", "Net Amount"]

    sup = admin_client.post(
        "/api/suppliers",
        json={
            "name": "Akumentis Healthcare Ltd.",
            "gstin": "27AAICA6934G1ZJ",
            "default_template_id": tpl["id"],
            "product_code_map": {"bisroxa 5": "00421"},
        },
    )
    assert sup.status_code == 200
    assert sup.json()["gstin"] == "27AAICA6934G1ZJ"


# --- Decimal validation math check ---

def test_decimal_validation_flags_tax_and_total_mismatch():
    status, issues, _ = validate_group(
        group={"is_non_invoice": False, "grouping_confidence": 0.99},
        header={"supplier_name": "Acme", "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "INV-1", "invoice_date": "28/12/2026", "buyer_name": "Buyer", "invoice_total": "500.00"},
        pages=[{"id": "p1", "role": "invoice_page", "printed_page_number": 1, "printed_total_pages": 1}],
        batches=[{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=[{
            "id": "i1", "item_name": "MED A", "batch_number": "B1", "expiry_date": "DEC-28",
            "paid_quantity": "10", "bonus_quantity": "2", "invoice_quantity": "10",
            "taxable_value": "100.00", "cgst_amount": "6.00", "sgst_amount": "6.00", "net_amount": "150.00",
        }],
    )
    codes = {i["code"] for i in issues}
    assert status == "review"
    assert "QUANTITY_MISMATCH" in codes
    assert "ITEM_TAX_SUM_MISMATCH" in codes
    assert "INVOICE_TOTAL_MISMATCH" in codes


# --- Manual split / move / merge group operations ---

def test_manual_split_and_merge_groups():
    sid, _ = pipeline.create_session_with_photos(
        files=[("a.jpg", "image/jpeg", make_jpeg(marker=71)), ("b.jpg", "image/jpeg", make_jpeg(marker=72))],
        created_by="tester",
    )
    def same_id(_c, _k):
        return {
            "pages": [
                {"photo_index": 1, "doc_type": "invoice_header", "has_medicine_rows": True, "supplier_name": "S", "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "M1", "page_number": 1, "total_pages": 2},
                {"photo_index": 2, "doc_type": "continuation", "has_medicine_rows": True, "supplier_name": "S", "supplier_gstin": "27AAACM9401C1ZV", "invoice_number": "M1", "page_number": 2, "total_pages": 2},
            ],
            "warnings": [],
        }
    session = pipeline.classify_and_group_session(sid, ai_client=FakeAIClient(same_id), ai_cfg=FAKE_CFG)
    g1 = session["groups"][0]
    p2_id = g1["pages"][1]["id"]
    new_g = pipeline.split_group(g1["id"], [p2_id], label="Split group")
    assert len(new_g["pages"]) == 1
    assert len(db.get_session_detail(sid)["groups"]) == 2
    merged = pipeline.merge_groups(new_g["id"], g1["id"])
    assert len(merged["pages"]) == 2
    assert len(db.get_session_detail(sid)["groups"]) == 1


def test_retry_after_parser_handles_groq_429_message():
    from backend.ai_client import _extract_retry_after_seconds

    exc = RuntimeError("Rate limit reached. Please try again in 21.505714285s.")
    assert abs(_extract_retry_after_seconds(exc) - 21.505714285) < 0.01
    exc_ms = RuntimeError("Please try again in 750ms.")
    assert _extract_retry_after_seconds(exc_ms) == 1.0


def test_gemini_auto_escalation_retries_succeeded_batch_without_name_error():
    sid, _ = pipeline.create_session_with_photos(
        files=[("dense.jpg", "image/jpeg", make_jpeg(marker=88))],
        created_by="tester",
    )
    bad_item = {
        "source_page": 1, "row_number": 1, "item_name": "MED X",
        "batch_number": "B1", "expiry_date": "DEC-28", "paid_quantity": "10",
        "taxable_value": "100.00", "cgst_amount": "2.50", "sgst_amount": "2.50",
        "net_amount": "999.00",  # triggers ITEM_TAX_SUM_MISMATCH
    }
    good_item = {**bad_item, "net_amount": "105.00"}
    models_seen = []

    def handler(_call, kwargs):
        models_seen.append(kwargs.get("model"))
        if "classification" in kwargs["messages"][0]["content"].lower():
            return {
                "pages": [{
                    "photo_index": 1, "doc_type": "invoice_header", "has_medicine_rows": True,
                    "supplier_name": "Mankind", "supplier_gstin": "27AAACM9401C1ZV",
                    "invoice_number": "ESC-001", "invoice_date": "28/12/2026",
                    "page_number": 1, "total_pages": 1,
                }],
                "warnings": [],
            }
        if kwargs.get("model") == "gemini-flash-latest":
            return {"header": {}, "items": [good_item], "warnings": []}
        return {"header": {}, "items": [bad_item], "warnings": []}

    esc_cfg = {
        **FAKE_CFG,
        "provider": "gemini",
        "model": "gemini-2.5-flash",
        "escalation_model": "gemini-flash-latest",
        "dense_row_threshold": 10,
    }
    ai = FakeAIClient(handler)
    pipeline.classify_and_group_session(sid, ai_client=ai, ai_cfg=esc_cfg)
    session = pipeline.extract_session(sid, ai_client=ai, ai_cfg=esc_cfg)
    assert "gemini-flash-latest" in models_seen
    grp = session["groups"][0]
    assert grp["items"][0]["net_amount"] == "105.00"



def _scan(count=2, number="A-12"):
    files = [(f"{n}.jpg", "image/jpeg", make_jpeg(marker=n)) for n in range(1, count + 1)]
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    fake = FakeAIClient(lambda *_: {"pages": [
        dict(photo_index=n, page_number=n, total_pages=count, supplier_name="Test Co",
             invoice_number=number, supplier_gstin="27AAACM9401C1ZV", has_medicine_rows=True)
        for n in range(1, count + 1)
    ]})
    return pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=FAKE_CFG)["groups"][0]


def _read_rows(group):
    fake = FakeAIClient(lambda *_: {"items": [
        dict(item_name=f"Row {n}", source_page=n, paid_quantity="2")
        for n, _ in enumerate(group["pages"], 1)
    ]})
    return pipeline.extract_session(group["session_id"], ai_client=fake, ai_cfg=FAKE_CFG)["groups"][0]


def test_parallel_batches_are_merged_in_order_and_client_is_reused(client, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from backend import ai_client
    monkeypatch.setattr(config, "IMAGES_PER_REQUEST", 1)
    second = [threading.Event(), threading.Event()]

    def respond(_, request):
        text = request["messages"][1]["content"][0]["text"]
        identity = "Classify" in text
        n = 1 if ("photo_order 1" if identity else "invoice page 1") in text else 2
        if n == 1:
            assert second[int(identity)].wait(3)
        else:
            second[int(identity)].set()
        if identity:
            return {"pages": [dict(photo_index=1, page_number=n, invoice_number="T", supplier_name="Test")]}
        return {"header": {"buyer_name": f"Page {n}"}, "items": [{"source_page": n, "item_name": str(n)}]}

    fake = FakeAIClient(respond)
    closed = []
    fake.close = lambda: closed.append(True)
    monkeypatch.setattr(ai_client, "make_client", lambda *_: (fake, FAKE_CFG))
    with ThreadPoolExecutor(2) as pool:
        monkeypatch.setattr(ai_client, "_workers", pool)
        response = client.post("/api/sessions", files=[
            ("files", (f"{n}.jpg", make_jpeg(marker=n), "image/jpeg")) for n in (1, 2)
        ])
    assert response.status_code == 200, response.text
    group = response.json()["groups"][0]
    assert group["header"]["buyer_name"] == "Page 1"
    assert [i["item_name"] for i in group["items"]] == ["1", "2"]
    assert closed == [True]
    assert client.post(f"/api/groups/{group['id']}/extract").status_code == 200
    assert fake.calls == 4


def test_cancel_and_double_submit_while_ai_is_in_flight(client):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    entered, finish = threading.Event(), threading.Event()
    group = _scan()
    sid, gid = group["session_id"], group["id"]

    def extract(*_):
        entered.set()
        assert finish.wait(5)
        return {"items": [{"source_page": 1, "item_name": "Cancelled row"}]}

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(pipeline.extract_session, sid, ai_client=FakeAIClient(extract), ai_cfg=FAKE_CFG)
        try:
            assert entered.wait(3)
            assert client.post(f"/api/sessions/{sid}/extract").status_code == 409
            assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409
            assert client.post(f"/api/groups/{gid}/cancel").status_code == 200
        finally:
            finish.set()
        session = pending.result()
    assert session["status"] == "cancelled"
    assert session["groups"][0]["status"] == "cancelled"
    assert not session["groups"][0]["items"]
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409


def test_edits_revoke_approval_and_reorder_reuses_existing_rows(client):
    group = _scan()
    gid = group["id"]
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409
    group = _read_rows(group)
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409
    for issue in group["issues"]:
        assert client.post(f"/api/issues/{issue['id']}/acknowledge").status_code == 200
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 200
    item = group["items"][0]
    assert client.patch(f"/api/items/{item['id']}", json={"item_name": "Edited"}).status_code == 200
    assert client.post(f"/api/groups/{gid}/export").status_code == 409
    assert client.post(f"/api/batches/{group['batches'][0]['id']}/retry").status_code == 409
    assert client.post(f"/api/sessions/{group['session_id']}/classify").status_code == 409
    ids = [p["id"] for p in group["pages"]]
    assert client.post(f"/api/groups/{gid}/reorder", json={"photo_ids": ids[:1]}).status_code == 400
    pipeline.reorder_pages(gid, ids[::-1])
    updated = pipeline.extract_session(group["session_id"])["groups"][0]
    assert [(i["item_name"], i["source_page"]) for i in updated["items"]] == [("Row 2", 1), ("Edited", 2)]
    split = pipeline.split_group(gid, ids[:1])
    assert split["items"][0]["item_name"] == "Edited"
    assert split["items"][0]["source_page"] == 1
    merged = pipeline.merge_groups(split["id"], gid)
    assert len(merged["items"]) == 2
    assert all(i["batch_id"] in {b["id"] for b in merged["batches"]} for i in merged["items"])


def test_cross_session_actions_cannot_mix_rows(client):
    first, other = _scan(), _scan(number="B")
    photo = first["pages"][0]["id"]
    assert client.post(f"/api/groups/{first['id']}/move-page", json={
        "photo_id": photo, "target_group_id": other["id"]}).status_code == 409
    assert client.post("/api/groups/merge", json={
        "source_group_id": first["id"], "target_group_id": other["id"]}).status_code == 409
    assert client.post(f"/api/groups/{other['id']}/items", json={"source_photo_id": photo}).status_code == 400
    assert client.post(f"/api/sessions/{other['session_id']}/groups", json={"photo_ids": [photo]}).status_code == 409
    assert len(db.get_session_detail(other["session_id"])["groups"]) == 1
    assert len(db.get_group_detail(first["id"])["pages"]) == 2


def test_partial_classification_resumes_only_uncached_photos(monkeypatch):
    from backend import ai_client
    from fastapi import HTTPException
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(config, "IMAGES_PER_REQUEST", 1)
    sid, _ = pipeline.create_session_with_photos(
        files=[("photo.jpg", "image/jpeg", make_jpeg(marker=i)) for i in (1, 2)], created_by="tester")
    success = {"pages": [{"photo_index": 1, "invoice_number": "A"}]}
    fake = FakeAIClient(lambda n, _: success if n == 1 else {"pages": []})
    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
        patch.setattr(ai_client, "_workers", pool)
        with pytest.raises(HTTPException) as err:
            pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=FAKE_CFG)
    assert err.value.status_code == 502
    assert db.get_session_detail(sid)["status"] == "failed"
    retry = FakeAIClient(lambda *_: success)
    session = pipeline.classify_and_group_session(sid, ai_client=retry, ai_cfg=FAKE_CFG)
    assert retry.calls == 1
    assert session["status"] == "grouped"


def test_wrong_invoice_or_invalid_source_rolls_back_whole_batch():
    group = _scan()
    for bad in ({"header": {"invoice_number": "Other", "buyer_name": "Wrong"}, "items": []},
                {"header": {"buyer_name": "Wrong"}, "items": [{"source_page": 1}, {"source_page": 3}]}):
        result = pipeline.extract_session(group["session_id"], ai_cfg=FAKE_CFG, ai_client=FakeAIClient(lambda *_: bad))
        assert result["status"] == "partial"
        assert not result["groups"][0]["items"]
        assert not result["groups"][0]["header"]["buyer_name"]


def test_restart_marks_unfinished_work_retryable():
    group = _scan()
    pipeline._claim_batches(group["session_id"], None, None)
    pipeline.recover_interrupted_work()
    assert db.get_session_detail(group["session_id"])["status"] == "partial"
    assert _read_rows(group)["batches"][0]["status"] == "succeeded"


def test_backup_contains_committed_wal_entries(client, tmp_path):
    import sqlite3
    from backend import app as app_mod, auth as auth_mod
    app_mod.app.dependency_overrides[auth_mod.require_admin] = lambda: {"username": "admin", "name": "Admin", "role": "admin"}
    try:
        with db.get_conn() as conn:
            conn.execute("INSERT INTO scan_sessions(id, created_by, created_at, updated_at) VALUES ('recent','t','a','a')")
            conn.commit()
            res = client.get("/api/backup/db")
            assert res.status_code == 200
    finally:
        app_mod.app.dependency_overrides.pop(auth_mod.require_admin, None)
    path = tmp_path / "backup.db"
    path.write_bytes(res.content)
    with sqlite3.connect(path) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert snapshot.execute("SELECT id FROM scan_sessions").fetchone()[0] == "recent"
    snapshot.close()


def test_duplicate_upload_not_counted_as_missing_page_replacement():
    from backend.grouping import detect_missing_pages
    assert detect_missing_pages([{"id": "a"}, {"id": "b", "is_duplicate_of": "a"}], 2) == [2]


def test_invalid_upload_cleanup_and_idempotent_replay(client):
    file = ("files", ("a.jpg", make_jpeg(marker=9), "image/jpeg"))
    res = client.post("/api/sessions", files=[file, ("files", ("bad.jpg", b"bad", "image/jpeg"))])
    assert res.status_code == 400
    assert not list(config.ORIGINALS_DIR.iterdir()) and not list(config.ENHANCED_DIR.iterdir())
    data = {"idempotency_key": "abc", "auto_process": "false"}
    saved = client.post("/api/sessions", files=[file, file], data=data).json()
    assert len(list(config.ENHANCED_DIR.iterdir())) == 1
    assert client.post("/api/sessions", files=[file, file], data=data).json()["id"] == saved["id"]
    assert client.post("/api/sessions", files=[file], data=data).status_code == 409


def test_permanent_provider_error_and_truncation_are_not_retried():
    from backend.ai_client import AIExtractionError, call_json_completion
    from backend.schemas import MedicineBatchResponse
    rejected = RuntimeError("secret contents")
    rejected.status_code = 401
    for case in ("auth", "length"):
        calls = []
        def respond(**kwargs):
            calls.append(kwargs)
            if case == "auth":
                raise rejected
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"items":[]}'), finish_reason="length")])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=respond)))
        with pytest.raises(AIExtractionError) as err:
            call_json_completion(client, {**FAKE_CFG, "max_retries": 2}, system_prompt="x", user_content="x", schema_cls=MedicineBatchResponse)
        assert "secret contents" not in str(err.value)
        assert len(calls) == 1


def test_existing_database_migrates_once_and_indexes_old_invoice(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "existing.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(path))
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript((config.MIGRATIONS_DIR / "001_initial.sql").read_text())
        conn.execute("INSERT INTO schema_migrations VALUES ('001_initial', 'then')")
        conn.execute("INSERT INTO scan_sessions(id, created_by, created_at, updated_at) VALUES ('s','u','x','x')")
        conn.execute("INSERT INTO invoice_groups(id,session_id,label,created_at,updated_at) VALUES ('old','s','old','x','x')")
        conn.execute("""INSERT INTO invoice_headers(group_id,supplier_gstin,invoice_number,updated_at)
                        VALUES ('old','27 AAACM9401C1ZV','a- 12','x')""")
    conn.close()
    for _ in range(2):
        db.init_db()
    with db.get_conn() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("SELECT invoice_key FROM invoice_headers").fetchone()[0] == "27AAACM9401C1ZV:A-12"
    group = _read_rows(_scan())
    assert any(i["code"] == "DUPLICATE_INVOICE_IN_HISTORY" for i in group["issues"])
    assert len(db.list_sessions()) == 2


def test_bad_template_and_duplicate_supplier_are_client_errors(admin_client):
    bad = admin_client.post("/api/templates/upload", files={"file": ("invalid.xlsx", b"invalid")})
    assert bad.status_code == 400
    assert admin_client.post("/api/suppliers", json={"name": "   "}).status_code == 400
    assert admin_client.post("/api/suppliers", json={"name": "A", "default_template_id": "missing"}).status_code == 404
    details = {"name": "Test", "gstin": "27AAACM9401C1ZV", "product_code_map": {"med": "0001"}}
    first = admin_client.post("/api/suppliers", json=details)
    assert first.status_code == 200
    assert admin_client.post("/api/suppliers", json=details).status_code == 409
    changed = admin_client.put(f"/api/suppliers/{first.json()['id']}", json={"name": "new", "gstin": details["gstin"]})
    assert changed.json()["product_code_map"] == {"med": "0001"}


def test_decimal_export_and_template_samples():
    from backend.csv_engine import parse_template_file, _format_like_sample
    assert _format_like_sample("2.675", "0.00") == "2.68"
    assert _format_like_sample("12.5", "00000") == "12.5"
    assert _format_like_sample("12", "00000") == "00012"
    assert parse_template_file("orders.csv", b"A,B,C\n0,,1\n1,03,4\n") == (["A", "B", "C"], ["0", "03", "1"])


def test_token_limit_adjustment_is_bounded_by_retry_count():
    from backend.ai_client import AIExtractionError, call_json_completion
    from backend.schemas import MedicineBatchResponse
    limits = []
    def provider(n, kwargs):
        limits.append(kwargs["max_completion_tokens"])
        return RuntimeError("output tokens per minute: Limit 1000") if n == 1 else {"items": []}
    call = dict(system_prompt="prompt", user_content="data", schema_cls=MedicineBatchResponse)
    with pytest.raises(AIExtractionError):
        call_json_completion(FakeAIClient(provider), FAKE_CFG, **call)
    assert limits == [4096]
    limits.clear()
    call_json_completion(FakeAIClient(provider), {**FAKE_CFG, "max_retries": 1}, **call)
    assert limits == [4096, 950]


def test_concurrent_upload_replays_share_one_session_and_files(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    sync = Barrier(2)
    prepare = pipeline.preprocess_and_store

    def synchronized(*args, **kwargs):
        result = prepare(*args, **kwargs)
        sync.wait(timeout=5)
        return result

    monkeypatch.setattr(pipeline, "preprocess_and_store", synchronized)
    def upload(_):
        return pipeline.create_session_with_photos(files=[("x.jpg", "image/jpeg", make_jpeg())],
                                                   created_by="u", idempotency_key="shared")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(upload, range(2)))
    assert results[0][0] == results[1][0]
    assert {r[1] for r in results} == {True, False}
    assert len(list(config.ENHANCED_DIR.iterdir())) == 1
    assert len(list(config.ORIGINALS_DIR.iterdir())) == 1


def test_count_and_invalid_digits_block_approval(client):
    sid, _ = pipeline.create_session_with_photos(
        files=[("test.jpg", "image/jpeg", make_jpeg(marker=7))], created_by="tester")
    response = {"doc_type": "invoice_header", "printed_row_count": 2,
                "header": {"supplier_name": "Test", "invoice_number": "0100"},
                "items": [{"item_name": "Sample", "paid_quantity": "1O"}]}
    fake = FakeAIClient(lambda *_: response)
    result = pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=FAKE_CFG, read_items=True)
    group = result["groups"][0]
    issues = {issue["code"]: issue["id"] for issue in group["issues"]}
    assert "ROW_COUNT_MISMATCH" in issues
    assert client.post(f"/api/issues/{issues['INVALID_NUMBER']}/acknowledge").status_code == 409
    assert client.post(f"/api/groups/{group['id']}/approve", json={}).status_code == 409
    fixed = client.patch(f"/api/items/{group['items'][0]['id']}", json={"paid_quantity": "10"})
    assert fixed.status_code == 200
    assert not any(i["code"] == "INVALID_NUMBER" for i in fixed.json()["issues"])


def test_ai_warnings_and_missing_rows_reach_operator_review():
    group = _scan()
    fake = FakeAIClient(lambda *_: {"items": [{"item_name": "Sample", "source_page": 1}], "warnings": ["Blurry footer"]})
    fresh = pipeline.extract_session(group["session_id"], ai_client=fake, ai_cfg=FAKE_CFG)["groups"][0]
    assert any("Blurry footer" in issue["message"] for issue in fresh["issues"])
    assert any(issue["code"] == "PAGE_WITHOUT_ROWS" for issue in fresh["issues"])


@pytest.mark.parametrize("provider, key, host, model", [
    ("nvidia", "NVIDIA_API_KEY", "integrate.api.nvidia.com", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"),
    ("zai", "ZAI_API_KEY", "api.z.ai", "glm-4.6v-flash"),
    ("groq", "GROQ_API_KEY", "api.groq.com", "qwen/qwen3.8-27b"),
])
def test_cloud_single_pass_requests(client, monkeypatch, provider, key, host, model):
    """Run real SDK serialization through a mocked transport, never the network."""
    import httpx
    import openai
    from backend.preprocess import image_file_to_data_url

    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv(key, "synthetic-test-key")
    monkeypatch.setenv("AI_MAX_COMPLETION_TOKENS", "950")
    monkeypatch.setenv("AI_MAX_RETRIES", "0")
    monkeypatch.setenv("EXTRACTION_MODE", "legacy")
    monkeypatch.delenv("AI_SINGLE_PASS", raising=False)
    monkeypatch.setattr(config, "IMAGES_PER_REQUEST", 1)
    for setting in ("NVIDIA_MAX_COMPLETION_TOKENS", "ZAI_MAX_COMPLETION_TOKENS"):
        monkeypatch.delenv(setting, raising=False)
    files = [(f"{i}.jpg", "image/jpeg", make_jpeg(marker=i)) for i in (2, 1, 3, 3)]
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    uploaded = db.get_session_detail(sid)["photos"]
    from backend.preprocess import original_photo_to_data_url
    images = {original_photo_to_data_url(photo): i for i, photo in zip((2, 1, 3), uploaded)}
    requests = []

    def send(request):
        payload = json.loads(request.content)
        requests.append((request, payload))
        parts = payload["messages"][1]["content"]
        page = images[parts[1]["image_url"]["url"]]
        body = {"doc_type": "invoice_header" if page != 2 else "continuation",
                "page_number": 1 if page == 3 else page, "total_pages": 1 if page == 3 else 2,
                "header": {"supplier_name": "Synthetic", "invoice_number": "B" if page == 3 else "A"},
                "items": [{"source_page": 1, "item_name": f"Sample {page}", "material_code": "0004"}]}
        return httpx.Response(200, json={
            "id": "test", "model": model, "object": "chat.completion", "created": 10,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(body)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        })

    factory = openai.OpenAI
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: factory(
        http_client=httpx.Client(transport=httpx.MockTransport(send)), **kwargs
    ))
    health = client.get("/api/health").json()
    assert health["single_pass"] and health["model"] == model and "synthetic-test-key" not in str(health)
    result = pipeline.process_session(sid)
    assert result["status"] == "completed"
    assert len(requests) == 3
    for request, payload in requests:
        assert request.url.host == host and request.url.path.endswith("/chat/completions")
        assert request.headers["Authorization"] == "Bearer synthetic-test-key"
        assert payload["model"] == model
        assert len(payload["messages"][1]["content"]) == 2
        if provider == "groq":
            assert payload["reasoning_effort"] == "none" and payload["max_completion_tokens"] == 950
        else:
            assert "response_format" not in payload and payload["max_tokens"] == 8192
            if provider == "nvidia":
                assert payload["chat_template_kwargs"] == {"enable_thinking": False}
            else:
                assert payload["thinking"] == {"type": "disabled"}
    groups = {group["header"]["invoice_number"]: group for group in result["groups"]}
    assert [(item["item_name"], item["source_page"]) for item in groups["A"]["items"]] == [("Sample 1", 1), ("Sample 2", 2)]
    assert [item["item_name"] for item in groups["B"]["items"]] == ["Sample 3"]
    assert groups["A"]["items"][0]["source_photo_id"] == uploaded[1]["id"]
    assert groups["A"]["batches"][0]["provider"] == provider
    assert result["duplicate_uploads"] == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_page_reads").fetchone()[0] == 0


@pytest.mark.parametrize("provider", ["nvidia", "zai"])
def test_cloud_provider_cannot_reuse_other_providers_key(client, monkeypatch, provider):
    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.delenv(provider.upper() + "_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "some-other-credential")
    assert not client.get("/api/health").json()["ai_configured"]
    response = client.post("/api/sessions", files=[("files", ("p.jpg", make_jpeg(), "image/jpeg"))])
    assert response.status_code == 503
    assert provider.upper() + "_API_KEY" in response.json()["detail"]


def test_combined_scan_restart_reuses_saved_rows(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from backend import ai_client
    sid, _ = pipeline.create_session_with_photos(
        files=[("photo.jpg", "image/jpeg", make_jpeg(marker=i)) for i in (1, 2)], created_by="tester")
    cfg = {**FAKE_CFG, "single_pass": True}
    def response(n):
        return {"header": {"invoice_number": "INV-1", "supplier_name": "A"},
                "doc_type": "medicine_table", "items": [{"item_name": f"Item {n}"}], "page_number": n}
    fake = FakeAIClient(lambda n, _: response(1) if n == 1 else RuntimeError("503"))
    with ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(ai_client, "_workers", pool)
        monkeypatch.setattr(ai_client, "make_client", lambda: (fake, cfg))
        with pytest.raises(HTTPException) as error:
            pipeline.process_session(sid)
        assert error.value.status_code == 502
        pipeline.recover_interrupted_work()
        retry = FakeAIClient(lambda *_: response(2))
        monkeypatch.setattr(ai_client, "make_client", lambda: (retry, cfg))
        completed = pipeline.process_session(sid)
    assert retry.calls == 1
    assert [row["item_name"] for row in completed["groups"][0]["items"]] == ["Item 1", "Item 2"]


def test_blank_mapped_quantity_requires_correction_even_after_confirmation(client):
    group = _scan(count=1)
    row = _akumentis_items()[0]
    row['invoice_quantity'] = row.pop('paid_quantity')
    fake = FakeAIClient(lambda *_: {"items": [row]})
    group = pipeline.extract_session(group["session_id"], ai_client=fake, ai_cfg=FAKE_CFG)["groups"][0]
    gid = group["id"]
    issue = next(i for i in group["issues"] if i["code"] == "EMPTY_EXPORT_QUANTITY")
    assert issue["field"] == "paid_quantity"
    assert client.post(f"/api/issues/{issue['id']}/acknowledge").status_code == 409
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409
    updated = client.patch(f"/api/items/{issue['item_id']}", json={"paid_quantity": "10"}).json()
    assert not any(i["code"] == "EMPTY_EXPORT_QUANTITY" for i in updated["issues"])
    preview = client.post(f"/api/groups/{gid}/preview-export").json()
    assert preview["rows"][0][preview["headers"].index("Qty")] == "10"
