from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import config, db, pipeline
from backend.ocr import OcrEngine, OcrLine, OcrPageResult, OcrWord, detect_layout_regions


def _make_jpeg(marker: int = 1) -> bytes:
    img = Image.new("RGB", (400, 300), "white")
    img.putpixel((marker % 400, (marker * 5) % 300), (10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_v05.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "PHOTOS_DIR", tmp_path / "photos")
    monkeypatch.setattr(config, "ORIGINALS_DIR", tmp_path / "photos" / "originals")
    monkeypatch.setattr(config, "ENHANCED_DIR", tmp_path / "photos" / "enhanced")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    db.init_db()
    yield


class FakeAI:
    def __init__(self, inv_no: str):
        self.inv_no = inv_no
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        sys_prompt = kwargs["messages"][0]["content"].lower()
        if "classification" in sys_prompt:
            body = {
                "pages": [{
                    "photo_index": 1, "doc_type": "invoice_header", "has_medicine_rows": True,
                    "supplier_name": "Zuventus Healthcare Ltd.", "supplier_gstin": "27AAACZ1513C1ZT",
                    "invoice_number": self.inv_no, "invoice_date": "28/12/2026",
                    "page_number": 1, "total_pages": 1,
                }],
                "warnings": [],
            }
        else:
            body = {
                "header": {"invoice_number": self.inv_no},
                "items": [{
                    "source_page": 1, "row_number": 1,
                    "item_name": "ATHENA VITANOVA D3", "batch_number": "NMZH2606",
                    "expiry_date": "07/2028", "paid_quantity": "10", "net_amount": "53.32",
                }],
                "warnings": [],
            }
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(body)), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10),
        )


class MockOcrWithSlash(OcrEngine):
    name = "mock_ocr"

    def __init__(self):
        self.calls = 0

    def available(self) -> bool:
        return True

    def recognize_crop(self, image, *, psm: int = 7) -> tuple[str, float]:
        return "ZIPU019157/29", 0.96

    def recognize_image(self, image_path, *, page_number: int = 1, orig_size=None) -> OcrPageResult:
        self.calls += 1
        return OcrPageResult(
            engine="mock_ocr",
            page_number=page_number,
            width=400,
            height=300,
            orig_width=400,
            orig_height=300,
            full_text="Invoice No: ZIPU019157/29",
            lines=[
                OcrLine(
                    text="Invoice No: ZIPU019157/29",
                    bbox=[10, 10, 300, 40],
                    orig_bbox=[10, 10, 300, 40],
                    confidence=0.95,
                    words=[OcrWord("Invoice", [10, 10, 80, 40], [10, 10, 80, 40], 0.95)],
                )
            ],
        )


def test_extract_session_runs_ocr_automatically_and_flags_slash_conflict():
    sid, _ = pipeline.create_session_with_photos(
        files=[("zuv.jpg", "image/jpeg", _make_jpeg(1))],
        created_by="tester",
    )
    ai = FakeAI(inv_no="ZIPU01915729")  # Vision dropped the slash!
    cfg = {"provider": "groq", "model": "qwen/qwen3.8-27b", "max_retries": 0, "temperature": 0.1, "max_completion_tokens": 2048}
    ocr = MockOcrWithSlash()

    pipeline.classify_and_group_session(sid, ai_client=ai, ai_cfg=cfg)
    session = pipeline.extract_session(sid, ai_client=ai, ai_cfg=cfg, ocr_engine=ocr)

    # 1. OCR ran automatically without manual /evidence/verify call.
    assert ocr.calls == 1
    grp = session["groups"][0]
    assert len(grp["items"]) == 1

    # 2. OCR cache + evidence table persisted in SQLite.
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ocr_cache").fetchone()[0] == 1
        ev = conn.execute("SELECT * FROM critical_field_evidence WHERE group_id = ? AND field_name = 'invoice_number'", (grp["id"],)).fetchone()
        assert ev is not None
        assert ev["ocr_value"] == "ZIPU019157/29"
        assert ev["vision_value"] == "ZIPU01915729"
        assert ev["raw_value"] == "ZIPU019157/29"
        assert ev["status"] == "review"

    # 3. Conflict surfaced as OCR_AI_CONFLICT validation issue.
    assert any(i["code"] == "OCR_AI_CONFLICT" for i in grp["issues"])

    # 4. Re-running OCR stage is idempotent (no duplicate items, no duplicate conflict issues).
    pipeline.run_ocr_stage_for_group(grp["id"], ocr_engine=ocr)
    updated = db.get_group_detail(grp["id"])
    assert len(updated["items"]) == 1
    assert sum(1 for i in updated["issues"] if i["code"] == "OCR_AI_CONFLICT") == 1


def test_multiline_mankind_style_table_header_detected():
    ocr = OcrPageResult(
        engine="tesseract",
        page_number=1,
        width=1600,
        height=900,
        orig_width=1600,
        orig_height=900,
        full_text="",
        lines=[
            OcrLine(text="TAX INVOICE MANKIND PHARMA LTD.", bbox=[350, 80, 900, 105], orig_bbox=[350, 80, 900, 105], confidence=0.8),
            OcrLine(text="Material Description", bbox=[315, 358, 700, 375], orig_bbox=[315, 358, 700, 375], confidence=0.5),
            OcrLine(text="Mfg Name Mfg Date", bbox=[401, 370, 900, 385], orig_bbox=[401, 370, 900, 385], confidence=0.5),
            OcrLine(text="Batch Qty Amount", bbox=[733, 382, 1200, 398], orig_bbox=[733, 382, 1200, 398], confidence=0.6),
            OcrLine(text="Exp Date Disc Net Amo", bbox=[824, 393, 1400, 410], orig_bbox=[824, 393, 1400, 410], confidence=0.5),
            OcrLine(text="1 EMPAGLYDE-L 10 TABS 12 677.76", bbox=[315, 430, 1300, 450], orig_bbox=[315, 430, 1300, 450], confidence=0.7),
            OcrLine(text="Grand Total 677.76", bbox=[315, 500, 1300, 520], orig_bbox=[315, 500, 1300, 520], confidence=0.8),
        ],
    )
    regions = detect_layout_regions(ocr)
    region_types = [r.region_type for r in regions]
    assert "table_header" in region_types
    assert "medicine_body" in region_types
    assert "totals" in region_types

