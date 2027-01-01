"""Choose a reading direction using local OCR. Never transcribe OCR guesses into an invoice."""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess

from PIL import Image, ImageOps

VOCABULARY = set("""
invoice gst gstin cgst sgst igst date ltd supply amount code address total road pharma tax bill state
buyer batch qty mrp name medical terms page pack rate bank drug description goods number material
tablets price value expiry taxable transport payment customer discount net quantity order sales
gross scheme hsn ptr pts mfg exp free disc grand payable product pharmaceuticals macleods mankind
""".split())


def _score(image: Image.Image, binary: str) -> tuple[int, int]:
    data = io.BytesIO()
    image.save(data, format="PNG")
    result = subprocess.run(
        [binary, "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
        input=data.getvalue(), capture_output=True, check=True, timeout=10,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    words = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        fields = line.split("\t", 11)
        if len(fields) == 12 and fields[0] == "5" and float(fields[10]) >= 50:
            words.extend(re.findall(r"[a-z]{3,}", fields[11].lower()))
    hits = len(VOCABULARY.intersection(words))
    return len(words) + 5 * hits, hits


def reading_rotation(image: Image.Image) -> tuple[int, str | None]:
    """Return counterclockwise degrees and a preprocessing note. Prefer no rotation on ties."""
    if max(image.size) < 700:
        return 0, None
    binary = shutil.which("tesseract")
    if not binary:
        return 0, "Auto-rotation unavailable. Check page direction."
    sample = ImageOps.grayscale(image)
    sample.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    scores = {}
    for angle in (0, 90, 270, 180):
        try:
            scores[angle] = _score(sample.rotate(angle, expand=True) if angle else sample, binary)
        except (OSError, subprocess.SubprocessError, ValueError):
            # A timeout on a sideways view must not discard a successful reading.
            continue
        score, hits = scores[angle]
        if hits >= 8 and score >= 80 and (angle == 0 or hits >= 14) and all(score > other * 1.6 for a, (other, _) in scores.items() if a != angle):
            return (angle, f"Rotated {angle}° counterclockwise using local text recognition") if angle else (0, None)
    if len(scores) < 2:
        return 0, "Auto-rotation unavailable. Check page direction."
    best, second = sorted(scores, key=scores.get, reverse=True)[:2]
    score, hits = scores[best]
    ratio = 1.35 if hits >= 5 else 1.6
    if hits < 3 or score < max(25, scores[second][0] * ratio):
        return 0, "Uncertain text orientation. Check page direction and image clarity."
    if best:
        return best, f"Rotated {best}° counterclockwise using local text recognition"
    return 0, None
