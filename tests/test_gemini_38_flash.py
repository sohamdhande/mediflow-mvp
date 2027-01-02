"""Tests for Gemini 3.8 Flash free-tier settings, original photos, and rate-limit retries."""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageOps

from backend import ai_client, config, preprocess, row_reread
from backend.schemas import MedicineBatchResponse


def test_gemini_38_flash_omits_temperature_and_never_sends_none_or_minimal(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_AUTO_ESCALATE", raising=False)
    monkeypatch.setenv("GEMINI_ESCALATION_MODEL", "gemini-pro-latest")
    cfg = config.get_ai_settings()
    assert cfg["model"] == "gemini-3.8-flash"
    assert cfg["images_per_request"] == 1
    assert cfg["escalation_model"] == ""

    # Even if auto-escalate were set, never switch to a Pro model.
    monkeypatch.setenv("GEMINI_AUTO_ESCALATE", "true")
    assert config.get_ai_settings()["escalation_model"] == ""

    sent = []

    class FakeCompletions:
        def create(self, **kwargs):
            sent.append(kwargs)
            if len(sent) == 1:
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content='{"items":'))],
                    usage=None,
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"header":{},"items":[],"warnings":[]}'))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    fake = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    monkeypatch.setenv("GEMINI_REASONING_EFFORT", "medium")
    ai_client.call_json_completion(
        fake,
        {"provider": "gemini", "model": "gemini-3.8-flash", "temperature": 0.1, "max_completion_tokens": 24576, "max_retries": 0},
        system_prompt="s",
        user_content="u",
        schema_cls=MedicineBatchResponse,
    )
    assert all("temperature" not in call for call in sent)
    assert [call["reasoning_effort"] for call in sent] == ["medium", "low"]

    # Explicit "none" / "minimal" are clamped to "low" for gemini-3.8-flash.
    for bad in ("none", "minimal"):
        opts = ai_client._generation_options(
            {"provider": "gemini", "model": "gemini-3.8-flash"}, 2048, effort_override=bad
        )
        assert opts["reasoning_effort"] == "low"

    # Daily quota (RPD) fails fast with clear non-paid message.
    rpd_exc = RuntimeError("Quota exceeded for requests per day (RPD)")
    rpd_exc.status_code = 429
    rpd_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: (_ for _ in ()).throw(rpd_exc))))
    with pytest.raises(ai_client.AIExtractionError) as info:
        ai_client.call_json_completion(
            rpd_client,
            {"provider": "gemini", "model": "gemini-3.8-flash", "max_retries": 2, "max_completion_tokens": 4096},
            system_prompt="s", user_content="u", schema_cls=MedicineBatchResponse,
        )
    assert info.value.retryable is False
    assert "paid model" in str(info.value).lower()


def test_gemini_38_flash_rpm_wait_limit_allows_120s():
    assert ai_client.MAX_RATE_LIMIT_WAIT_SECONDS >= 120.0
    assert ai_client.MAX_SCHEDULED_RATE_RETRIES >= 5


def test_original_photo_to_data_url_preserves_full_res_bytes_and_rotates_losslessly(tmp_path):
    # 1. Upright 2600x1800 WEBP: exact bytes preserved, real image/webp MIME, NO resize/re-encode.
    orig_webp = tmp_path / "bill.webp"
    buf = io.BytesIO()
    Image.new("RGB", (2600, 1800), (240, 240, 240)).save(buf, format="WEBP", quality=90)
    raw_webp = buf.getvalue()
    orig_webp.write_bytes(raw_webp)
    url = preprocess.original_photo_to_data_url({"original_path": str(orig_webp), "enhanced_path": str(tmp_path / "missing.jpg")})
    assert url.startswith("data:image/webp;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == raw_webp

    # 2. EXIF-rotated 2400x1200 JPEG: transposed to 1200x2400 at full resolution (no 2048 cap).
    exif_jpg = tmp_path / "rot.jpg"
    im = Image.new("RGB", (2400, 1200), (255, 255, 255))
    exif = im.getexif()
    exif[274] = 6  # Rotate 90 CW to display upright
    im.save(exif_jpg, format="JPEG", quality=95, exif=exif.tobytes())
    rot_url = preprocess.original_photo_to_data_url({"original_path": str(exif_jpg)})
    assert rot_url.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(rot_url.split(",", 1)[1]))) as out:
        assert out.size == (1200, 2400)


def test_row_reread_uses_original_and_low_effort_for_gemini(tmp_path):
    orig = tmp_path / "orig.png"
    enh = tmp_path / "enh.jpg"
    # Red pixel in original vs blue in enhanced proves original is always preferred even when evidence.original=False.
    Image.new("RGB", (1000, 1000), (255, 0, 0)).save(orig, format="PNG")
    Image.new("RGB", (1000, 1000), (0, 0, 255)).save(enh, format="JPEG")
    crop = row_reread.crop_bytes({"original_path": str(orig), "enhanced_path": str(enh)}, {"original": False, "band": [0.1, 0.2]})
    with Image.open(io.BytesIO(crop)) as cim:
        r, g, b = cim.getpixel((10, 10))
        assert r > 200 and b < 50

    seen = []
    class FakeCompletions:
        def create(self, **kwargs):
            seen.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"item_name":"A"}'))],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )
    fake = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    row_reread.read_crop(fake, {"provider": "gemini", "model": "gemini-3.8-flash", "max_completion_tokens": 2048}, crop, ["Item"])
    assert len(seen) == 1
    assert "temperature" not in seen[0]
    assert seen[0]["reasoning_effort"] == "low"

