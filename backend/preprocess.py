from __future__ import annotations

import base64
import hashlib
import io
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from backend import config
from backend.orientation import reading_rotation

Image.MAX_IMAGE_PIXELS = config.MAX_IMAGE_PIXELS


def compute_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _to_rgb_white_bg(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background
    return img.convert("RGB")


def _check_image(img: Image.Image) -> None:
    if img.width * img.height > config.MAX_IMAGE_PIXELS:
        raise HTTPException(413, "Image dimensions exceed the pixel limit.")
    if img.format not in ("JPEG", "PNG", "WEBP"):
        raise HTTPException(415, "Unsupported image format. Use JPG, PNG or WEBP.")


def normalize_image(raw: bytes, max_dim: int = 2400) -> tuple[str, str]:
    """Quick single-image normalizer (kept for backward compatibility)."""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            _check_image(img)
            img = ImageOps.exif_transpose(img)
            img = _to_rgb_white_bg(img)
            img.thumbnail((max_dim, max_dim))
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=88, optimize=True)
            return base64.b64encode(out.getvalue()).decode("ascii"), "image/jpeg"
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=400, detail="One uploaded file is not a valid or safe image.") from exc


def preprocess_and_store(
    raw: bytes, photo_id: str, original_ext: str = ".jpg", *, digest: str | None = None, preferred_angle: int | None = None
) -> dict[str, Any]:
    """Stage 1: Preserve original image and generate an OCR-enhanced copy without cropping columns."""
    config.ensure_data_dirs()
    sha256 = digest or compute_sha256(raw)
    notes: list[str] = []

    try:
        with Image.open(io.BytesIO(raw)) as img:
            _check_image(img)
            media = Image.MIME[img.format]
            orientation = img.getexif().get(274, 1)
            ImageOps.exif_transpose(img, in_place=True)
            if orientation in range(2, 9):
                notes.append("EXIF orientation corrected")
            width, height = img.size

            # Keep original bytes untouched on disk.
            safe_ext = original_ext.lower() if original_ext.lower() in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"
            original_path = config.ORIGINALS_DIR / f"{photo_id}{safe_ext}"

            # Build enhanced processing copy: gentle autocontrast + slight contrast & sharpness boost.
            # Never crop boundaries blindly so invoice table columns are never lost.
            enhanced = img if img.mode == "RGB" else _to_rgb_white_bg(img)
            enhanced.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            if enhanced.size != (width, height):
                notes.append(f"Resized from {width}x{height} to {enhanced.size[0]}x{enhanced.size[1]}")

            rotation, note = (
                reading_rotation(enhanced, preferred_angle=preferred_angle)
                if preferred_angle is not None
                else reading_rotation(enhanced)
            )
            if rotation:
                enhanced = enhanced.rotate(rotation, expand=True)
            if note:
                notes.append(note)
            enhanced = ImageOps.autocontrast(enhanced, cutoff=0.5)
            enhanced = ImageEnhance.Contrast(enhanced).enhance(1.12)
            enhanced = ImageEnhance.Sharpness(enhanced).enhance(1.18)
            notes.append("Applied subtle autocontrast, contrast, and sharpness enhancement")

            enhanced_path = config.ENHANCED_DIR / f"{photo_id}.jpg"
            try:
                original_path.write_bytes(raw)
                enhanced.save(enhanced_path, format="JPEG", quality=90, optimize=True)
            except Exception:
                original_path.unlink(missing_ok=True)
                enhanced_path.unlink(missing_ok=True)
                raise

            return {
                "sha256": sha256,
                "content_type": media,
                "width": width,
                "height": height,
                "original_path": str(original_path),
                "enhanced_path": str(enhanced_path),
                "rotation_angle": rotation,
                "notes": notes,
            }
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=400, detail="One uploaded file is not a valid or safe image.") from exc


def _mime_for_path(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "image/jpeg"


def _detected_rotation_angle(photo: dict[str, Any]) -> int:
    import json as _json
    import re as _re

    angle = photo.get("rotation_angle")
    if isinstance(angle, int) and angle in (90, 180, 270):
        return angle
    notes = photo.get("preprocess_notes")
    if notes is None and photo.get("preprocess_notes_json"):
        try:
            notes = _json.loads(photo["preprocess_notes_json"])
        except (TypeError, ValueError):
            notes = []
    for note in notes or ():
        m = _re.search(r"Rotated (\d+)° counterclockwise", str(note))
        if m and int(m.group(1)) in (90, 180, 270):
            return int(m.group(1))
    return 0


def original_photo_to_data_url(photo: dict[str, Any]) -> str:
    """Send full-resolution original bytes without resize, sharpening, or contrast changes.

    Only applies lossless EXIF/90°-multiple rotation when the photo needs uprighting.
    Falls back to enhanced_path only if original_path is absent on disk.
    """
    photo = dict(photo)
    orig = photo.get("original_path")
    path = orig if orig and Path(orig).is_file() else photo.get("enhanced_path")
    if not path or not Path(path).is_file():
        raise FileNotFoundError("Photo file is missing.")
    using_orig = bool(orig and path == orig)
    if not using_orig:
        return image_file_to_data_url(path)

    rotation = _detected_rotation_angle(photo)
    with Image.open(path) as img:
        orientation = img.getexif().get(274, 1)
        if orientation not in range(2, 9) and not rotation:
            data = Path(path).read_bytes()
            mime = Image.MIME.get(img.format or "", _mime_for_path(path))
            return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        ImageOps.exif_transpose(img, in_place=True)
        out_img = img.rotate(rotation, expand=True) if rotation else img
        out = io.BytesIO()
        if img.format == "PNG":
            out_img.save(out, format="PNG")
            mime = "image/png"
        else:
            rgb = out_img if out_img.mode == "RGB" else _to_rgb_white_bg(out_img)
            rgb.save(out, format="JPEG", quality=95, subsampling=0)
            mime = "image/jpeg"
        return f"data:{mime};base64,{base64.b64encode(out.getvalue()).decode('ascii')}"


def image_file_to_data_url(path: str | Path, max_dim: int | None = None, quality: int = 88) -> str:
    if max_dim is None:
        data = Path(path).read_bytes()
        mime = _mime_for_path(path)
    else:
        with Image.open(path) as img:
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=quality, optimize=True)
            data = out.getvalue()
            mime = "image/jpeg"
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"

