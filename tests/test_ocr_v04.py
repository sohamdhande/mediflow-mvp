from __future__ import annotations

import io
import sys
from pathlib import Path

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.csv_engine import render_xlsx_bytes
from backend.ocr import (
    OcrLine,
    OcrPageResult,
    OcrWord,
    PaddleOcrEngine,
    detect_column_bands,
    detect_layout_regions,
    extract_labeled_fields,
    extract_table_rows_from_ocr,
    get_ocr_adapter,
)
from tests.benchmark_ocr import character_error_rate, score_extraction


def _word(text: str, x1: int, y1: int, x2: int, y2: int, conf: float = 0.95) -> OcrWord:
    return OcrWord(text=text, bbox=[x1, y1, x2, y2], orig_bbox=[x1, y1, x2, y2], confidence=conf)


def _line(words: list[OcrWord]) -> OcrLine:
    bbox = [min(w.bbox[0] for w in words), min(w.bbox[1] for w in words), max(w.bbox[2] for w in words), max(w.bbox[3] for w in words)]
    return OcrLine(
        text=" ".join(w.text for w in words),
        bbox=bbox,
        orig_bbox=bbox,
        confidence=sum(w.confidence for w in words) / len(words),
        words=words,
    )


def test_layout_and_multiline_table_reconstruction_ruled_and_unruled():
    ocr = OcrPageResult(
        engine="mock",
        page_number=1,
        width=1200,
        height=1600,
        orig_width=1200,
        orig_height=1600,
        full_text="",
        lines=[
            _line([_word("Tax", 20, 40, 80, 70), _word("Invoice", 90, 40, 180, 70), _word("No:", 190, 40, 240, 70), _word("ZIPU019157/29", 250, 40, 460, 70)]),
            _line([_word("GSTIN:", 20, 80, 110, 110), _word("27AAACZ1513C1ZT", 120, 80, 340, 110)]),
            # Table header row
            _line([
                _word("Sr", 20, 200, 60, 230),
                _word("Description", 120, 200, 320, 230),
                _word("HSN", 420, 200, 490, 230),
                _word("Pack", 520, 200, 590, 230),
                _word("Batch", 620, 200, 710, 230),
                _word("Exp", 750, 200, 820, 230),
                _word("Qty", 860, 200, 910, 230),
                _word("MRP", 940, 200, 1000, 230),
                _word("Net", 1040, 200, 1120, 230),
            ]),
            # Multi-line medicine row 1 (Line 1: name/pack/qty/net, Line 2: HSN/batch/exp)
            _line([
                _word("1", 20, 250, 45, 280),
                _word("ATHENA", 120, 250, 210, 280),
                _word("VITANOVA", 220, 250, 340, 280),
                _word("1X5ML", 520, 250, 590, 280),
                _word("10", 860, 250, 900, 280),
                _word("53.32", 940, 250, 1000, 280),
                _word("533.20", 1040, 250, 1120, 280),
            ]),
            _line([
                _word("30049099", 420, 285, 505, 315),
                _word("NMZH2606", 620, 285, 730, 315),
                _word("07/2028", 750, 285, 840, 315),
            ]),
            # Medicine row 2
            _line([
                _word("2", 20, 340, 45, 370),
                _word("BISROXA", 120, 340, 220, 370),
                _word("5", 230, 340, 250, 370),
                _word("30049099", 420, 340, 505, 370),
                _word("10T", 520, 340, 570, 370),
                _word("AK002", 620, 340, 700, 370),
                _word("12/2028", 750, 340, 840, 370),
                _word("5", 860, 340, 885, 370),
                _word("120.00", 940, 340, 1010, 370),
                _word("600.00", 1040, 340, 1120, 370),
            ]),
            _line([_word("Grand", 20, 420, 100, 450), _word("Total", 110, 420, 180, 450), _word("1133.20", 1040, 420, 1140, 450)]),
            _line([_word("Authorized", 20, 500, 140, 530), _word("Signatory", 150, 500, 260, 530)]),
        ],
    )

    regions = detect_layout_regions(ocr)
    types = [r.region_type for r in regions]
    assert "header" in types
    assert "table_header" in types
    assert "medicine_body" in types
    assert "totals" in types

    fields = extract_labeled_fields(ocr)
    assert fields["invoice_number"]["value"] == "ZIPU019157/29"
    assert fields["supplier_gstin"]["value"] == "27AAACZ1513C1ZT"

    rows = extract_table_rows_from_ocr(ocr, photo_id="pht_zuv_1")
    assert len(rows) == 2
    r1 = rows[0]
    assert r1.row_number == 1
    assert r1.source_photo_id == "pht_zuv_1"
    assert "ATHENA" in (r1.item_name_raw or "")
    assert r1.hsn_code_raw == "30049099"
    assert r1.batch_number_raw == "NMZH2606"
    assert r1.expiry_date_raw == "07/2028"
    assert r1.mrp_raw == "53.32"
    assert r1.net_amount_raw == "533.20"
    assert r1.item_code_raw is None  # never fabricated from HSN!

    r2 = rows[1]
    assert r2.row_number == 2
    assert r2.batch_number_raw == "AK002"
    assert r2.invoice_quantity_raw == "5"


def test_paddle_adapter_lazy_fallback_safe():
    pad = PaddleOcrEngine()
    # Must never crash even when paddleocr/paddlepaddle are not installed.
    res = pad.recognize_image("nonexistent.jpg")
    if not pad.available():
        assert res.full_text == ""
        assert res.warnings
    adapter = get_ocr_adapter("paddle")
    assert adapter.name in ("paddle", "tesseract")


def test_xlsx_export_preserves_slashes_and_leading_zeros_as_text():
    xlsx = render_xlsx_bytes(
        ["Invoice number", "Item_Code", "BatchNo", "Expiry", "Net Amount"],
        [["ZIPU019157/29", "000123", "NMZH2606", "07/2028", "53.32"]],
    )
    wb = load_workbook(io.BytesIO(xlsx))
    ws = wb.active
    assert ws["A2"].value == "ZIPU019157/29"
    assert ws["A2"].number_format == "@"
    assert ws["B2"].value == "000123"
    assert ws["B2"].number_format == "@"
    assert ws["E2"].value == "53.32"


def test_benchmark_cer_and_row_scoring():
    assert character_error_rate("ZIPU019157/29", "ZIPU019157/29") == 0.0
    assert character_error_rate("ZIPU019157/29", "ZIPU01915729") > 0.0

    truth = {
        "header": {"invoice_number": "ZIPU019157/29", "supplier_gstin": "27AAACZ1513C1ZT", "buyer_gstin": "27AANFS0213N1ZZ"},
        "items": [{"item_name_raw": "BISROXA 5", "batch_number_raw": "AK002", "expiry_date_raw": "12/2028"}],
    }
    extracted = {
        "header": {"invoice_number": "ZIPU019157/29", "supplier_gstin": "27AAACZ1513C1ZT", "buyer_gstin": "27AANFS0213N1ZZ"},
        "items": [{"item_name_raw": "BISROXA 5", "batch_number_raw": "AK002", "expiry_date_raw": "12/2028"}],
    }
    report = score_extraction(truth, extracted)
    assert report["headers"]["invoice_number"]["exact_match"] is True
    assert report["row_precision"] == 1.0
    assert report["row_recall"] == 1.0
    assert report["batch_exact_accuracy"] == 1.0

