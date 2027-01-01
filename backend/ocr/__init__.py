"""Modular OCR-first package for MediFlow v0.4."""
from backend.ocr.base import (
    LayoutRegion,
    NullOcrEngine,
    OcrEngine,
    OcrLine,
    OcrPageResult,
    OcrWord,
    StructuredMedicineRow,
    get_ocr_adapter,
)
from backend.ocr.field_extractor import extract_labeled_fields
from backend.ocr.layout_detector import detect_layout_regions
from backend.ocr.paddle_engine import PaddleOcrEngine
from backend.ocr.table_extractor import detect_column_bands, extract_table_rows_from_ocr
from backend.ocr.tesseract_engine import TesseractOcrEngine

__all__ = [
    "LayoutRegion",
    "NullOcrEngine",
    "OcrEngine",
    "OcrLine",
    "OcrPageResult",
    "OcrWord",
    "PaddleOcrEngine",
    "StructuredMedicineRow",
    "TesseractOcrEngine",
    "detect_column_bands",
    "detect_layout_regions",
    "extract_labeled_fields",
    "extract_table_rows_from_ocr",
    "get_ocr_adapter",
]

