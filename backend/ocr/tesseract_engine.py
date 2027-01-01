"""Lightweight CPU Tesseract OCR adapter preserving exact punctuation & leading zeros."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageEnhance, ImageOps

from backend.ocr.base import OcrEngine, OcrLine, OcrPageResult, OcrWord, scale_bbox


def prepare_ocr_variants(image: Image.Image) -> list[Image.Image]:
    """Generate grayscale & crisp high-contrast variants for OCR comparison (never alters raw text)."""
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
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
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
                text=text,  # preserve exact punctuation & leading zeros
                bbox=bbox,
                orig_bbox=scale_bbox(bbox, (pw, ph), osize),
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
                    orig_bbox=scale_bbox(lbbox, (pw, ph), osize),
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
