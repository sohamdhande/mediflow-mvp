"""Modular OCR engine interface with lightweight CPU Tesseract implementation.

Preserves exact printed punctuation (/, -, ., ,) and leading zeros.
Never strips characters or autocorrects identifiers.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance, ImageOps


@dataclass
class OcrWord:
    text: str
    bbox: list[int]  # [x1, y1, x2, y2] in processed image coords
    orig_bbox: list[int]  # [x1, y1, x2, y2] in original image coords
    confidence: float  # 0.0 .. 1.0
    line_num: int
    block_num: int
    par_num: int


@dataclass
class OcrLine:
    text: str
    bbox: list[int]
    orig_bbox: list[int]
    confidence: float
    words: list[OcrWord] = field(default_factory=list)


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class OcrEngine(ABC):
    name: str = "base"

    @abstractmethod
    def available(self) -> bool:
        ...

    @abstractmethod
    def recognize_image(self, image_path: str | Path, *, page_number: int = 1, orig_size: tuple[int, int] | None = None) -> OcrPageResult:
        ...

    @abstractmethod
    def recognize_crop(self, image: Image.Image, *, psm: int = 7) -> tuple[str, float]:
        ...


def _scale_bbox(bbox: list[int], proc_size: tuple[int, int], orig_size: tuple[int, int]) -> list[int]:
    pw, ph = max(1, proc_size[0]), max(1, proc_size[1])
    ow, oh = orig_size
    sx, sy = ow / pw, oh / ph
    return [
        max(0, min(ow, round(bbox[0] * sx))),
        max(0, min(oh, round(bbox[1] * sy))),
        max(0, min(ow, round(bbox[2] * sx))),
        max(0, min(oh, round(bbox[3] * sy))),
    ]


def prepare_ocr_variants(image: Image.Image) -> list[Image.Image]:
    """Generate grayscale & crisp high-contrast variants for OCR comparison."""
    gray = ImageOps.grayscale(image)
    auto = ImageOps.autocontrast(gray, cutoff=0.5)
    sharp = ImageEnhance.Sharpness(ImageEnhance.Contrast(auto).enhance(1.3)).enhance(1.35)
    return [auto, sharp]


class TesseractOcrEngine(OcrEngine):
    name = "tesseract"

    def __init__(self, lang: str = "eng") -> None:
        self.lang = lang
        self.binary = shutil.which("tesseract")

    def available(self) -> bool:
        return bool(self.binary)

    def _run_tsv(self, image: Image.Image, *, psm: int = 6, timeout: int = 25) -> list[str]:
        if not self.binary:
            return []
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        res = subprocess.run(
            [self.binary, "stdin", "stdout", "-l", self.lang, "--psm", str(psm), "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=timeout,
            check=True,
        )
        return res.stdout.decode("utf-8", errors="replace").splitlines()[1:]

    def recognize_image(
        self,
        image_path: str | Path,
        *,
        page_number: int = 1,
        orig_size: tuple[int, int] | None = None,
    ) -> OcrPageResult:
        with Image.open(image_path) as raw:
            img = ImageOps.exif_transpose(raw).convert("RGB")
            pw, ph = img.size
            osize = orig_size or (pw, ph)
            if not self.binary:
                return OcrPageResult(
                    engine=self.name,
                    page_number=page_number,
                    width=pw,
                    height=ph,
                    orig_width=osize[0],
                    orig_height=osize[1],
                    full_text="",
                    warnings=["Tesseract OCR binary not found on PATH."],
                )
            gray = ImageOps.autocontrast(ImageOps.grayscale(img), cutoff=0.5)
            try:
                rows = self._run_tsv(gray, psm=6, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                return OcrPageResult(
                    engine=self.name,
                    page_number=page_number,
                    width=pw,
                    height=ph,
                    orig_width=osize[0],
                    orig_height=osize[1],
                    full_text="",
                    warnings=[f"Tesseract failed: {type(exc).__name__}"],
                )

        words: list[OcrWord] = []
        line_groups: dict[tuple[int, int, int], list[OcrWord]] = {}
        for line in rows:
            parts = line.split("\t", 11)
            if len(parts) != 12 or parts[0] != "5":
                continue
            text = parts[11]
            if not text or not text.strip():
                continue
            try:
                conf_raw = float(parts[10])
                left, top, w, h = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
                block_num, par_num, line_num = int(parts[2]), int(parts[3]), int(parts[4])
            except ValueError:
                continue
            if conf_raw < 0:
                continue
            bbox = [left, top, left + w, top + h]
            word = OcrWord(
                text=text,  # preserve exact text & punctuation
                bbox=bbox,
                orig_bbox=_scale_bbox(bbox, (pw, ph), osize),
                confidence=max(0.0, min(1.0, conf_raw / 100.0)),
                line_num=line_num,
                block_num=block_num,
                par_num=par_num,
            )
            words.append(word)
            line_groups.setdefault((block_num, par_num, line_num), []).append(word)

        lines: list[OcrLine] = []
        for key in sorted(line_groups):
            lwords = line_groups[key]
            lx1 = min(w.bbox[0] for w in lwords)
            ly1 = min(w.bbox[1] for w in lwords)
            lx2 = max(w.bbox[2] for w in lwords)
            ly2 = max(w.bbox[3] for w in lwords)
            lbbox = [lx1, ly1, lx2, ly2]
            avg_conf = sum(w.confidence for w in lwords) / len(lwords)
            lines.append(
                OcrLine(
                    text=" ".join(w.text for w in lwords),
                    bbox=lbbox,
                    orig_bbox=_scale_bbox(lbbox, (pw, ph), osize),
                    confidence=round(avg_conf, 4),
                    words=lwords,
                )
            )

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
        """OCR a single high-resolution field crop preserving punctuation & separators."""
        if not self.binary:
            return "", 0.0
        # Upscale very small crops slightly with LANCZOS for crisper Tesseract segmentation.
        work = image.copy()
        if work.height < 64:
            scale = min(3, max(2, round(72 / max(1, work.height))))
            work = work.resize((work.width * scale, work.height * scale), Image.Resampling.LANCZOS)
        best_text = ""
        best_conf = 0.0
        for variant in prepare_ocr_variants(work):
            try:
                rows = self._run_tsv(variant, psm=psm, timeout=15)
            except (OSError, subprocess.SubprocessError):
                continue
            tokens: list[str] = []
            confs: list[float] = []
            for line in rows:
                parts = line.split("\t", 11)
                if len(parts) == 12 and parts[0] == "5" and parts[11].strip():
                    try:
                        c = float(parts[10])
                    except ValueError:
                        continue
                    if c >= 0:
                        tokens.append(parts[11].strip())
                        confs.append(max(0.0, min(1.0, c / 100.0)))
            text = " ".join(tokens).strip()
            avg_conf = (sum(confs) / len(confs)) if confs else 0.0
            if text and avg_conf >= best_conf:
                best_text, best_conf = text, avg_conf
        return best_text, round(best_conf, 4)


def get_ocr_engine() -> OcrEngine:
    choice = os.getenv("OCR_ENGINE", "tesseract").strip().lower()
    if choice in ("none", "off", "disabled"):
        return NullOcrEngine()
    return TesseractOcrEngine()


class NullOcrEngine(OcrEngine):
    name = "none"

    def available(self) -> bool:
        return False

    def recognize_image(self, image_path: str | Path, *, page_number: int = 1, orig_size: tuple[int, int] | None = None) -> OcrPageResult:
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
