"""Dedicated critical-field recognition, validation, crop evidence & candidate reconciliation.

Core rule: preserve every printed character (/, -, ., ,, leading zeros).
Never silently rewrite a raw identifier into a punctuation-stripped form.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from backend import config
from backend.ocr_engine import OcrEngine, OcrPageResult

GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_FORMAT_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

# Visually confusable character pairs (never auto-replaced without operator confirmation).
CONFUSABLE_GROUPS = (
    frozenset("O0"),
    frozenset("I1L"),
    frozenset("S5"),
    frozenset("B8"),
    frozenset("Z2"),
    frozenset("G6"),
)

LABEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "invoice_number": re.compile(r"(?:tax\s*invoice|invoice|inv|bill)\s*(?:no\.?|number|#)\s*[:\-]?", re.IGNORECASE),
    "invoice_date": re.compile(r"(?:invoice|inv|bill)\s*date\s*[:\-]?", re.IGNORECASE),
    "supplier_gstin": re.compile(r"gst(?:in|\s*no\.?)?\s*[:\-]?", re.IGNORECASE),
    "order_number": re.compile(r"(?:order|p\.?o\.?)\s*(?:no\.?|number)\s*[:\-]?", re.IGNORECASE),
    "irn": re.compile(r"\birn\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
    "eway_bill": re.compile(r"e[\-\s]?way\s*bill\s*(?:no\.?)?\s*[:\-]?", re.IGNORECASE),
}


def normalize_identifier_for_search(value: str | None) -> str:
    """
    Search/comparison-only normalized identifier.
    NEVER use this for CSV export or overwrite raw_value!
    """
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def validate_gstin_checksum(gstin: str | None) -> tuple[bool, str | None]:
    """Validate 15-character Indian GSTIN structure and mod-36 check digit."""
    if not gstin:
        return False, "GSTIN is empty."
    cleaned = re.sub(r"\s+", "", gstin.strip().upper())
    if len(cleaned) != 15 or not GSTIN_FORMAT_RE.match(cleaned):
        return False, f"'{gstin}' does not match the 15-character Indian GSTIN format."
    total = 0
    for idx, ch in enumerate(cleaned[:14]):
        val = GSTIN_CHARS.index(ch)
        factor = 2 if idx % 2 == 1 else 1
        prod = val * factor
        total += (prod // 36) + (prod % 36)
    expected = GSTIN_CHARS[(36 - (total % 36)) % 36]
    if cleaned[14] != expected:
        return False, f"GSTIN '{cleaned}' checksum mismatch (expected final char '{expected}', got '{cleaned[14]}')."
    return True, None


_MONTH_MAP = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04",
    "may": "05", "jun": "06", "jul": "07", "aug": "08",
    "sep": "09", "sept": "09", "oct": "10", "nov": "11", "dec": "12",
}


def parse_date_preserve_raw(value: str | None) -> dict[str, str | None]:
    """
    Parse pharmaceutical date formats while preserving the exact printed raw string.
    Supports MM/YY, MM/YYYY, MMM-YY, MMM-YYYY, DD/MM/YYYY, DD.MM.YYYY, DD-MM-YYYY.
    Returns {"raw": ..., "normalized": ..., "ambiguous": ...}.
    """
    if not value or not str(value).strip():
        return {"raw": None, "normalized": None, "ambiguous": None}
    raw = str(value).strip()

    # DD/MM/YYYY or DD-MM-YYYY or DD.MM.YYYY
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", raw)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return {"raw": raw, "normalized": f"{y:04d}-{mo:02d}-{d:02d}", "ambiguous": None}
        if 1 <= d <= 12 and 1 <= mo <= 31:
            return {"raw": raw, "normalized": None, "ambiguous": f"Ambiguous day/month order in '{raw}'."}

    # MM/YYYY or MM-YYYY
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{4})", raw)
    if m:
        mo, y = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return {"raw": raw, "normalized": f"{y:04d}-{mo:02d}", "ambiguous": None}

    # MM/YY or MM-YY
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{2})", raw)
    if m:
        mo, yy = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return {"raw": raw, "normalized": f"{2000 + yy:04d}-{mo:02d}", "ambiguous": None}

    # MMM-YY, MMM/YY, MMM-YYYY, MMM/YYYY
    m = re.fullmatch(r"([A-Za-z]{3,4})[\s/.\-]?(\d{2}|\d{4})", raw)
    if m:
        mo = _MONTH_MAP.get(m.group(1).lower())
        if mo:
            yr_str = m.group(2)
            yr = 2000 + int(yr_str) if len(yr_str) == 2 else int(yr_str)
            return {"raw": raw, "normalized": f"{yr:04d}-{mo}", "ambiguous": None}

    return {"raw": raw, "normalized": None, "ambiguous": f"Unrecognized date format '{raw}'."}


def _are_confusable(a: str, b: str) -> bool:
    if a == b:
        return False
    for grp in CONFUSABLE_GROUPS:
        if a.upper() in grp and b.upper() in grp:
            return True
    return False


def _detect_punctuation_or_confusable_diff(c1: str, c2: str) -> str | None:
    """Explain specifically why two candidates disagree (e.g. missing slash '/' or O vs 0)."""
    if c1 == c2:
        return None
    n1 = normalize_identifier_for_search(c1)
    n2 = normalize_identifier_for_search(c2)
    if n1 == n2:
        seps1 = "".join(ch for ch in c1 if not ch.isalnum())
        seps2 = "".join(ch for ch in c2 if not ch.isalnum())
        diff_seps = sorted(set(seps1) ^ set(seps2))
        sep_desc = f" ({', '.join(repr(s) for s in diff_seps)})" if diff_seps else ""
        return f"Punctuation mismatch{sep_desc}: '{c1}' vs '{c2}'. Verify exact printed separator."
    if len(c1) == len(c2):
        diffs = [(i, a, b) for i, (a, b) in enumerate(zip(c1, c2)) if a != b]
        if diffs and all(_are_confusable(a, b) for _, a, b in diffs):
            sample = ", ".join(f"'{a}' vs '{b}' at pos {i + 1}" for i, a, b in diffs[:3])
            return f"Confusable character ambiguity ({sample}): '{c1}' vs '{c2}'."
    return f"OCR and Vision disagree: '{c1}' vs '{c2}'."


def reconcile_field_candidates(
    *,
    field_name: str,
    ocr_value: str | None = None,
    vision_value: str | None = None,
    ocr_confidence: float | None = None,
    source_page: int | None = None,
    source_photo_id: str | None = None,
    source_bbox: list[int] | None = None,
) -> dict[str, Any]:
    """
    Compare OCR and Vision AI candidates WITHOUT blindly majority-voting or stripping punctuation.

    Key rule: if one candidate preserves a separator (like '/') and the other omits it
    (e.g. 'ZIPU019157/29' vs 'ZIPU01915729'), NEVER silently choose the stripped version —
    prefer the separator-bearing candidate and mark status='review' with an explicit reason!
    """
    ocr_clean = ocr_value.strip() if isinstance(ocr_value, str) and ocr_value.strip() else None
    vis_clean = vision_value.strip() if isinstance(vision_value, str) and vision_value.strip() else None

    if not ocr_clean and not vis_clean:
        return {
            "field_name": field_name,
            "raw_value": None,
            "normalized_value": None,
            "ocr_value": None,
            "vision_value": None,
            "confidence": 0.0,
            "status": "not_detected",
            "ambiguity_reason": None,
            "source_page": source_page,
            "source_photo_id": source_photo_id,
            "source_bbox": source_bbox,
        }

    ambiguity: str | None = None
    status = "review"
    conf = ocr_confidence if ocr_confidence is not None else 0.75

    if ocr_clean and vis_clean:
        if ocr_clean == vis_clean:
            raw_value = ocr_clean
            status = "verified"
            conf = round(max(conf, 0.92), 3)
        else:
            ambiguity = _detect_punctuation_or_confusable_diff(ocr_clean, vis_clean)
            n_ocr = normalize_identifier_for_search(ocr_clean)
            n_vis = normalize_identifier_for_search(vis_clean)
            if n_ocr == n_vis:
                # Prefer whichever candidate preserves explicit punctuation (e.g. '/' or '-'),
                # and ALWAYS mark REVIEW so the operator verifies the crop.
                ocr_seps = sum(1 for c in ocr_clean if c in "/-.")
                vis_seps = sum(1 for c in vis_clean if c in "/-.")
                raw_value = ocr_clean if ocr_seps > vis_seps else vis_clean
            else:
                raw_value = vis_clean  # keep vision as default editable value while flagging OCR conflict
            status = "review"
            conf = round(min(conf, 0.65), 3)
    elif vis_clean:
        raw_value = vis_clean
        status = "review"
        ambiguity = "Vision read only (no OCR confirmation)."
        conf = round(min(conf, 0.78), 3)
    else:
        raw_value = ocr_clean
        status = "review"
        ambiguity = "OCR read only (no Vision confirmation)."
        conf = round(min(conf, 0.75), 3)

    # Apply field-specific structural validation without altering raw_value!
    normalized_value: str | None
    if field_name in ("supplier_gstin", "buyer_gstin"):
        ok, err = validate_gstin_checksum(raw_value)
        normalized_value = normalize_identifier_for_search(raw_value)
        if not ok:
            status = "error" if status != "not_detected" else status
            ambiguity = f"{err} {ambiguity}".strip() if ambiguity else err
    elif field_name in ("invoice_date", "expiry_date", "manufacturing_date"):
        parsed = parse_date_preserve_raw(raw_value)
        normalized_value = parsed["normalized"]
        if parsed["ambiguous"]:
            status = "review"
            ambiguity = f"{parsed['ambiguous']} {ambiguity}".strip() if ambiguity else parsed["ambiguous"]
    else:
        normalized_value = normalize_identifier_for_search(raw_value)

    return {
        "field_name": field_name,
        "raw_value": raw_value,
        "normalized_value": normalized_value,
        "ocr_value": ocr_clean,
        "vision_value": vis_clean,
        "confidence": conf,
        "status": status,
        "ambiguity_reason": ambiguity,
        "source_page": source_page,
        "source_photo_id": source_photo_id,
        "source_bbox": source_bbox,
    }


def save_field_crop(
    image_path: str | Path,
    bbox: list[int],
    crop_id: str,
    *,
    padding: int = 16,
) -> Path:
    """Crop a critical-field region from the image (never modifies original) and save under data/photos/crops/."""
    crops_dir = config.PHOTOS_DIR / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(image_path) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        w, h = img.size
        x1 = max(0, int(bbox[0]) - padding)
        y1 = max(0, int(bbox[1]) - padding)
        x2 = min(w, int(bbox[2]) + padding)
        y2 = min(h, int(bbox[3]) + padding)
        if x2 <= x1 or y2 <= y1:
            raise ValueError("Invalid crop bounding box.")
        crop = img.crop((x1, y1, x2, y2))
        out_path = crops_dir / f"{crop_id}.jpg"
        crop.save(out_path, format="JPEG", quality=94)
        return out_path


def find_labeled_field_bboxes(ocr_result: OcrPageResult) -> dict[str, dict[str, Any]]:
    """
    Locate candidate critical fields and their bounding boxes using OCR line text & label patterns.
    Preserves exact printed punctuation (/, -, ., ,).
    """
    found: dict[str, dict[str, Any]] = {}
    for line in ocr_result.lines:
        txt = line.text.strip()
        if not txt:
            continue
        for field_name, pat in LABEL_PATTERNS.items():
            if field_name in found:
                continue
            m = pat.search(txt)
            if not m:
                continue
            tail = txt[m.end():].strip()
            # Take the first non-empty token after the label (keeps '/', '-', '.', digits intact!).
            token = tail.split()[0] if tail else ""
            if not token:
                continue
            if field_name == "invoice_number" and not any(ch.isdigit() for ch in token):
                continue
            if field_name == "supplier_gstin":
                cand = re.sub(r"[^A-Za-z0-9]", "", token).upper()
                if len(cand) < 15:
                    continue
                token = cand[:15]
            found[field_name] = {
                "value": token,
                "bbox": line.bbox,
                "orig_bbox": line.orig_bbox,
                "confidence": line.confidence,
            }
    return found


def verify_critical_fields_for_photo(
    *,
    photo_path: str | Path,
    ocr_engine: OcrEngine,
    vision_header: dict[str, Any],
    photo_id: str,
    page_number: int = 1,
) -> tuple[OcrPageResult, dict[str, dict[str, Any]]]:
    """Run OCR on a photo, locate labeled critical fields, and reconcile against Vision AI header."""
    ocr_result = ocr_engine.recognize_image(photo_path, page_number=page_number)
    located = find_labeled_field_bboxes(ocr_result)
    reconciled: dict[str, dict[str, Any]] = {}
    for field_name in ("invoice_number", "supplier_gstin", "buyer_gstin", "invoice_date", "order_number", "irn"):
        loc = located.get(field_name)
        ocr_val = loc["value"] if loc else None
        ocr_conf = loc["confidence"] if loc else None
        bbox = loc["bbox"] if loc else None
        vis_val = vision_header.get(field_name)
        reconciled[field_name] = reconcile_field_candidates(
            field_name=field_name,
            ocr_value=ocr_val,
            vision_value=vis_val,
            ocr_confidence=ocr_conf,
            source_page=page_number,
            source_photo_id=photo_id,
            source_bbox=bbox,
        )
    return ocr_result, reconciled
