"""Choose a reading direction using local OCR. Never transcribe OCR guesses into an invoice."""
from __future__ import annotations

import io
import logging
import os
import re
import shutil
import subprocess

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

VOCABULARY = set("""
invoice gst gstin cgst sgst igst date ltd supply amount code address total road pharma tax bill state
buyer batch qty mrp name medical terms page pack rate bank drug description goods number material
tablets price value expiry taxable transport payment customer discount net quantity order sales
gross scheme hsn ptr pts mfg exp free disc grand payable product pharmaceuticals macleods mankind
""".split())


def _score(image: Image.Image, binary: str) -> tuple[int, int]:
    data = io.BytesIO()
    image.save(data, format="PNG", compress_level=1)
    result = subprocess.run(
        [binary, "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
        input=data.getvalue(), capture_output=True, check=True, timeout=30,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    words = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        fields = line.split("\t", 11)
        if len(fields) == 12 and fields[0] == "5" and float(fields[10]) >= 50:
            words.extend(re.findall(r"[a-z]{3,}", fields[11].lower()))
    hits = len(VOCABULARY.intersection(words))
    return len(words) + 5 * hits, hits


def reading_rotation(image: Image.Image, *, preferred_angle: int | None = None) -> tuple[int, str | None]:
    """Return counterclockwise degrees and a preprocessing note. Prefer no rotation on ties."""
    if max(image.size) < 700:
        return 0, None
    binary = shutil.which("tesseract")
    if not binary:
        return 0, "Auto-rotation unavailable. Check page direction."
    # 1200px keeps strong invoice-word recall while cutting Tesseract time on constrained CPUs.
    sample = ImageOps.grayscale(image)
    sample.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
    scores = {}
    timed_out = []
    angles = [0, 90, 270, 180]
    if preferred_angle in (90, 180, 270):
        angles = [preferred_angle, *[a for a in angles if a != preferred_angle]]
    for angle in angles:
        try:
            scores[angle] = _score(sample.rotate(angle, expand=True) if angle else sample, binary)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            # A timeout on one view must not discard a successful reading, but log it clearly.
            timed_out.append(angle)
            logger.warning("orientation check failed at %d°: %s", angle, type(exc).__name__)
            continue
        score, hits = scores[angle]
        if hits >= 8 and score >= 80 and (angle == 0 or hits >= 10) and all(score > other * 1.6 for a, (other, _) in scores.items() if a != angle):
            logger.info("orientation selected %d° early (scores=%s)", angle, scores)
            return (angle, f"Rotated {angle}° counterclockwise using local text recognition") if angle else (0, None)
    if len(scores) < 2:
        return 0, "Auto-rotation unavailable. Check page direction."
    best, second = sorted(scores, key=scores.get, reverse=True)[:2]
    score, hits = scores[best]
    ratio = 1.35 if hits >= 5 else 1.6
    if hits < 3 or score < max(25, scores[second][0] * ratio):
        if timed_out:
            logger.warning("orientation uncertain after timeout(s) at %s (scores=%s)", timed_out, scores)
            return 0, "Auto-rotation timed out while checking page direction. Check page direction and retry."
        logger.info("orientation uncertain (scores=%s)", scores)
        return 0, "Uncertain text orientation. Check page direction and image clarity."
    if best:
        logger.info("orientation selected %d° (scores=%s)", best, scores)
        return best, f"Rotated {best}° counterclockwise using local text recognition"
    return 0, None
