"""Common OCR adapter interfaces and structured OCR-first data models."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image


@dataclass
class OcrWord:
    text: str
    bbox: list[int]       # [x1, y1, x2, y2] in processed image coords
    orig_bbox: list[int]  # [x1, y1, x2, y2] in original image coords
    confidence: float     # 0.0 .. 1.0
    line_num: int = 0
    block_num: int = 0
    par_num: int = 0


@dataclass
class OcrLine:
    text: str
    bbox: list[int]
    orig_bbox: list[int]
    confidence: float
    words: list[OcrWord] = field(default_factory=list)


@dataclass
class LayoutRegion:
    region_type: str  # header, table_header, medicine_body, totals, footer, manufacturer_heading
    bbox: list[int]
    lines: list[OcrLine] = field(default_factory=list)


@dataclass
class StructuredMedicineRow:
    """Strict OCR-first medicine row using *_raw authoritative strings."""
    source_page: int = 1
    source_photo_id: str | None = None
    row_number: int | None = None
    item_name_raw: str | None = None
    item_code_raw: str | None = None
    hsn_code_raw: str | None = None
    manufacturer_raw: str | None = None
    packing_raw: str | None = None
    batch_number_raw: str | None = None
    manufacturing_date_raw: str | None = None
    expiry_date_raw: str | None = None
    invoice_quantity_raw: str | None = None
    paid_quantity_raw: str | None = None
    bonus_quantity_raw: str | None = None
    purchase_rate_raw: str | None = None
    billing_rate_raw: str | None = None
    ptr_raw: str | None = None
    pts_raw: str | None = None
    mrp_raw: str | None = None
    discount_percent_raw: str | None = None
    discount_amount_raw: str | None = None
    taxable_value_raw: str | None = None
    cgst_rate_raw: str | None = None
    cgst_amount_raw: str | None = None
    sgst_rate_raw: str | None = None
    sgst_amount_raw: str | None = None
    igst_rate_raw: str | None = None
    igst_amount_raw: str | None = None
    net_amount_raw: str | None = None
    bbox: list[int] | None = None
    ocr_confidence: float = 0.0
    warnings: list[str] = field(default_factory=list)
    name_fragment: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_pipeline_item(self) -> dict[str, Any]:
        """Convert to MediFlow v0.2/v0.3 medicine_items field names (raw values preserved verbatim)."""
        return {
            "source_page": self.source_page,
            "source_photo_id": self.source_photo_id,
            "row_number": self.row_number,
            "material_code": self.item_code_raw,
            "item_name": self.item_name_raw,
            "hsn_code": self.hsn_code_raw,
            "manufacturer_name": self.manufacturer_raw,
            "pack": self.packing_raw,
            "batch_number": self.batch_number_raw,
            "manufacturing_date": self.manufacturing_date_raw,
            "expiry_date": self.expiry_date_raw,
            "invoice_quantity": self.invoice_quantity_raw,
            "paid_quantity": self.paid_quantity_raw,
            "bonus_quantity": self.bonus_quantity_raw,
            "purchase_rate": self.purchase_rate_raw,
            "billing_rate": self.billing_rate_raw,
            "ptr": self.ptr_raw,
            "pts": self.pts_raw,
            "mrp": self.mrp_raw,
            "discount_percent": self.discount_percent_raw,
            "discount_amount": self.discount_amount_raw,
            "taxable_value": self.taxable_value_raw,
            "cgst_rate": self.cgst_rate_raw,
            "cgst_amount": self.cgst_amount_raw,
            "sgst_rate": self.sgst_rate_raw,
            "sgst_amount": self.sgst_amount_raw,
            "igst_rate": self.igst_rate_raw,
            "igst_amount": self.igst_amount_raw,
            "net_amount": self.net_amount_raw,
            "warnings": list(self.warnings),
        }


@dataclass
class OcrPageResult:
    engine: str
    page_number: int
    width: int
    height: int
    orig_width: int
    orig_height: int
    full_text: str
    words: list[OcrWord] = field(default_factory=list)
    lines: list[OcrLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    image_variant: str = "original"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class OcrEngine(ABC):
    name: str = "base"

    @abstractmethod
    def available(self) -> bool:
        ...

    @abstractmethod
    def recognize_image(
        self,
        image_path: str | Path,
        *,
        page_number: int = 1,
        orig_size: tuple[int, int] | None = None,
    ) -> OcrPageResult:
        ...

    @abstractmethod
    def recognize_crop(self, image: Image.Image, *, psm: int = 7) -> tuple[str, float]:
        ...


class NullOcrEngine(OcrEngine):
    name = "none"

    def available(self) -> bool:
        return False

    def recognize_image(
        self,
        image_path: str | Path,
        *,
        page_number: int = 1,
        orig_size: tuple[int, int] | None = None,
    ) -> OcrPageResult:
        return OcrPageResult(
            engine=self.name,
            page_number=page_number,
            width=0,
            height=0,
            orig_width=orig_size[0] if orig_size else 0,
            orig_height=orig_size[1] if orig_size else 0,
            full_text="",
        )

    def recognize_crop(self, image: Image.Image, *, psm: int = 7) -> tuple[str, float]:
        return "", 0.0


def scale_bbox(bbox: list[int], proc_size: tuple[int, int], orig_size: tuple[int, int]) -> list[int]:
    pw, ph = max(1, proc_size[0]), max(1, proc_size[1])
    ow, oh = orig_size
    sx, sy = ow / pw, oh / ph
    return [
        max(0, min(ow, round(bbox[0] * sx))),
        max(0, min(oh, round(bbox[1] * sy))),
        max(0, min(ow, round(bbox[2] * sx))),
        max(0, min(oh, round(bbox[3] * sy))),
    ]


def get_ocr_adapter(name: str | None = None) -> OcrEngine:
    """
    Factory selecting the configured OCR adapter:
      - 'tesseract' (default): lightweight CPU engine (~40 MB RAM, Render Free safe).
      - 'paddle': optional PaddleOCR / PP-OCR adapter (lazy import; falls back cleanly if not installed).
      - 'none': disables local OCR.
    """
    choice = (name or os.getenv("OCR_ENGINE", "tesseract")).strip().lower()
    if choice in ("none", "off", "disabled"):
        return NullOcrEngine()
    if choice in ("paddle", "paddleocr"):
        from backend.ocr.paddle_engine import PaddleOcrEngine

        eng = PaddleOcrEngine()
        if eng.available():
            return eng
        # Fall back cleanly to Tesseract when paddleocr is not installed on low-RAM hosts.
        from backend.ocr.tesseract_engine import TesseractOcrEngine

        return TesseractOcrEngine()
    from backend.ocr.tesseract_engine import TesseractOcrEngine

    return TesseractOcrEngine()
