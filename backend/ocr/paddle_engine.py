"""Optional PaddleOCR / PP-OCR adapter (lazy-imported so low-RAM hosts like Render Free never bloat or OOM).

Install separately on a >=2GB RAM host:
    pip install paddlepaddle paddleocr
Then set OCR_ENGINE=paddle in .env.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from backend.ocr.base import OcrEngine, OcrLine, OcrPageResult, OcrWord, scale_bbox


class PaddleOcrEngine(OcrEngine):
    name = "paddle"

    def __init__(self, lang: str = "en") -> None:
        self.lang = lang
        self._ocr: Any = None
        self._checked = False
        self._available = False

    def available(self) -> bool:
        if not self._checked:
            self._checked = True
            try:
                import importlib.util

                self._available = (
                    importlib.util.find_spec("paddleocr") is not None
                    and importlib.util.find_spec("paddle") is not None
                )
            except Exception:
                self._available = False
        return self._available

    def _ensure_model(self) -> Any:
        if self._ocr is None:
            from paddleocr import PaddleOCR  # type: ignore[import-not-found]

            self._ocr = PaddleOCR(use_angle_cls=True, lang=self.lang, show_log=False)
        return self._ocr

    def recognize_image(
        self,
        image_path: str | Path,
        *,
        page_number: int = 1,
        orig_size: tuple[int, int] | None = None,
    ) -> OcrPageResult:
        if not self.available():
            return OcrPageResult(
                engine=self.name,
                page_number=page_number,
                width=0,
                height=0,
                orig_width=orig_size[0] if orig_size else 0,
                orig_height=orig_size[1] if orig_size else 0,
                full_text="",
                warnings=["PaddleOCR is not installed. Set OCR_ENGINE=tesseract or install paddlepaddle + paddleocr."],
            )
        with Image.open(image_path) as img:
            pw, ph = ImageOps.exif_transpose(img).size
        osize = orig_size or (pw, ph)
        model = self._ensure_model()
        raw_result = model.ocr(str(image_path), cls=True) or []
        lines: list[OcrLine] = []
        words: list[OcrWord] = []
        for idx, entry in enumerate(raw_result[0] if raw_result else []):
            quad, (text, conf) = entry[0], entry[1]
            xs = [int(p[0]) for p in quad]
            ys = [int(p[1]) for p in quad]
            bbox = [min(xs), min(ys), max(xs), max(ys)]
            obbox = scale_bbox(bbox, (pw, ph), osize)
            c = max(0.0, min(1.0, float(conf)))
            w = OcrWord(text=text, bbox=bbox, orig_bbox=obbox, confidence=round(c, 4), line_num=idx)
            words.append(w)
            lines.append(OcrLine(text=text, bbox=bbox, orig_bbox=obbox, confidence=round(c, 4), words=[w]))
        return OcrPageResult(
            engine=self.name,
            page_number=page_number,
            width=pw,
            height=ph,
            orig_width=osize[0],
            orig_height=osize[1],
            full_text="\n".join(ln.text for ln in lines),
            words=words,
            lines=lines,
        )

    def recognize_crop(self, image: Image.Image, *, psm: int = 7) -> tuple[str, float]:
        if not self.available():
            return "", 0.0
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
            image.save(tmp.name, format="PNG")
            res = self.recognize_image(tmp.name)
        if not res.lines:
            return "", 0.0
        text = " ".join(ln.text for ln in res.lines).strip()
        conf = sum(ln.confidence for ln in res.lines) / len(res.lines)
        return text, round(conf, 4)

