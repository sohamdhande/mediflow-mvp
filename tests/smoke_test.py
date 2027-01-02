import atexit
import base64
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_SMOKE_TMP = tempfile.TemporaryDirectory(prefix="mediflow_smoke_")
atexit.register(_SMOKE_TMP.cleanup)
os.environ["MEDIFLOW_DATA_DIR"] = _SMOKE_TMP.name
os.environ["MEDIFLOW_DB_PATH"] = str(Path(_SMOKE_TMP.name) / "smoke.db")

from backend.app import app, normalize_image
from backend.auth import hash_password, reset_auth_state_for_tests

TEST_PASSWORD = "Test-Strong-Password!99"
TEST_USERS_JSON = json.dumps({
    "tester": {"hash": hash_password(TEST_PASSWORD), "name": "Test Operator", "role": "operator"}
})


@pytest.fixture(autouse=True)
def isolated_auth(tmp_path, monkeypatch):
    from backend import app as app_mod, config, db
    data_dir = tmp_path / "data"
    db_path = data_dir / "mediflow.db"
    monkeypatch.setenv("MEDIFLOW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "PHOTOS_DIR", data_dir / "photos")
    monkeypatch.setattr(config, "ORIGINALS_DIR", data_dir / "photos" / "originals")
    monkeypatch.setattr(config, "ENHANCED_DIR", data_dir / "photos" / "enhanced")
    monkeypatch.setattr(config, "EXPORTS_DIR", data_dir / "exports")
    db.init_db()
    reset_auth_state_for_tests()
    monkeypatch.setenv("AUTH_USERS_JSON", TEST_USERS_JSON)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setattr(config, "IMAGES_PER_REQUEST", 3)
    monkeypatch.setattr(app_mod, "IMAGES_PER_REQUEST", 3)
    yield
    reset_auth_state_for_tests()


@pytest.fixture
def anon_client():
    return TestClient(app)


@pytest.fixture
def client():
    c = TestClient(app)
    res = c.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD})
    assert res.status_code == 200, res.text
    return c


def sample_jpeg() -> bytes:
    image = Image.new("RGB", (160, 220), "white")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def test_unauthenticated_access_is_blocked(anon_client):
    home = anon_client.get("/", follow_redirects=False)
    assert home.status_code == 302
    assert home.headers["location"] == "/login"
    assert anon_client.get("/login").status_code == 200
    assert anon_client.get("/manifest.webmanifest").status_code == 200
    assert anon_client.get("/static/app.js").status_code == 401
    assert anon_client.get("/templates/mankind_medivision_template.csv").status_code == 401
    assert anon_client.get("/api/auth/me").status_code == 401
    assert anon_client.post("/api/extract", files=[("files", ("p.jpg", sample_jpeg(), "image/jpeg"))]).status_code == 401
    # Minimal health response leaks no AI configuration details.
    health = anon_client.get("/api/health").json()
    assert health == {"status": "ok"}


def test_security_headers_present(anon_client):
    res = anon_client.get("/login")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in res.headers["content-security-policy"]
    assert res.headers["cache-control"] == "no-store"


def test_login_logout_and_rate_limit(anon_client):
    for _ in range(5):
        bad = anon_client.post("/api/auth/login", json={"username": "tester", "password": "wrong"})
        assert bad.status_code == 401
    locked = anon_client.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD})
    assert locked.status_code == 429
    assert "retry-after" in locked.headers

    reset_auth_state_for_tests()
    ok = anon_client.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD})
    assert ok.status_code == 200
    assert "httponly" in ok.headers["set-cookie"].lower()
    assert anon_client.get("/api/auth/me").json()["user"]["username"] == "tester"

    out = anon_client.post("/api/auth/logout")
    assert out.status_code == 200
    assert anon_client.get("/api/auth/me").status_code == 401


def test_cross_origin_post_rejected(client):
    res = client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert res.status_code == 403


def test_health_endpoint_defaults_to_groq_qwen(client, monkeypatch):
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["ai_provider"] == "groq"
    assert payload["model"] == "qwen/qwen3.8-27b"
    assert payload["ai_configured"] is False
    assert payload["max_photos"] == 20
    assert payload["max_invoice_pages"] == 20
    assert payload["images_per_request"] == 3


def test_home_and_manifest(client):
    assert client.get("/").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_mankind_template_has_expected_headers(client):
    response = client.get("/templates/mankind_medivision_template.csv")
    assert response.status_code == 200
    headers = response.content.decode("utf-8-sig").strip().split(",")
    assert len(headers) == 31
    assert headers[0] == "Invoice number"
    assert headers[-1] == "Manufaturer Name"


def test_groq_qwen_extraction_accepts_three_photos(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "test-server-key")
    monkeypatch.setenv("GROQ_MODEL", "qwen/qwen3.8-27b")

    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured["request"] = kwargs
            body = {"header": {"invoice_number": "TEST-001"}, "items": [], "warnings": []}
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(body)),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
            )

    class FakeClient:
        def __init__(self, **kwargs):
            captured["client"] = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeClient))
    with patch.dict("os.environ", {"GROQ_BASE_URL": "https://api.groq.com/openai/v1"}):
        photo = sample_jpeg()
        response = client.post(
            "/api/extract",
            files=[
                ("files", ("page-1.jpg", photo, "image/jpeg")),
                ("files", ("page-2.jpg", photo, "image/jpeg")),
                ("files", ("page-3.jpg", photo, "image/jpeg")),
            ],
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["header"]["invoice_number"] == "TEST-001"
    assert payload["processing"]["provider"] == "groq"
    assert payload["processing"]["model"] == "qwen/qwen3.8-27b"
    assert payload["processing"]["pages_received"] == 3
    assert payload["processing"]["chunks_total"] == 1
    assert captured["client"]["base_url"] == "https://api.groq.com/openai/v1"
    request = captured["request"]
    assert request["model"] == "qwen/qwen3.8-27b"
    assert request["response_format"] == {"type": "json_object"}
    user_content = request["messages"][1]["content"]
    assert sum(part["type"] == "image_url" for part in user_content) == 3


def test_ten_pages_are_split_into_four_ai_requests_and_merged(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "test-server-key")
    captured_requests = []

    class FakeCompletions:
        def create(self, **kwargs):
            captured_requests.append(kwargs)
            text_part = kwargs["messages"][1]["content"][0]["text"]
            match = re.search(r"pages (\d+) through (\d+) of a (\d+)-page", text_part)
            assert match, text_part
            first, last, total = map(int, match.groups())
            rows = []
            for page_number in range(first, last + 1):
                rows.append({
                    "material_code": f"CODE{page_number:02d}",
                    "item_name": f"MEDICINE PAGE {page_number}",
                    "batch_number": f"BATCH{page_number:02d}",
                    "expiry_date": "DEC-28",
                    "pack": "1X10",
                    "invoice_quantity": 10,
                    "net_amount": page_number * 100,
                    "source_page": page_number,
                    "warnings": [],
                })
            body = {
                "header": {"invoice_number": "TEN-PAGE-001", "supplier_name": "TEST PHARMA"},
                "items": rows,
                "warnings": [],
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(body)), finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
            )

    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeClient))
    photo = sample_jpeg()
    response = client.post(
        "/api/extract",
        files=[("files", (f"page-{n:02d}.jpg", photo, "image/jpeg")) for n in range(1, 11)],
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["header"]["invoice_number"] == "TEN-PAGE-001"
    assert len(result["items"]) == 10
    assert [item["source_page"] for item in result["items"]] == list(range(1, 11))
    assert result["processing"]["pages_received"] == 10
    assert result["processing"]["chunks_total"] == 4
    assert [(c["page_start"], c["page_end"]) for c in result["processing"]["chunks"]] == [
        (1, 3), (4, 6), (7, 9), (10, 10)
    ]
    counts = {int(re.search(r"pages (\d+)", req["messages"][1]["content"][0]["text"]).group(1)):
              sum(part["type"] == "image_url" for part in req["messages"][1]["content"])
              for req in captured_requests}
    assert counts == {1: 3, 4: 3, 7: 3, 10: 1}
    assert all(req["model"] == "qwen/qwen3.8-27b" for req in captured_requests)


def test_twenty_one_pages_are_rejected(client):
    photo = sample_jpeg()
    response = client.post(
        "/api/extract",
        files=[("files", (f"page-{n}.jpg", photo, "image/jpeg")) for n in range(1, 22)],
    )
    assert response.status_code == 400
    assert "1 and 20 photos" in response.json()["detail"]


def test_placeholder_api_key_is_treated_as_unconfigured(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "replace_with_your_groq_api_key")
    health = client.get("/api/health").json()
    assert health["ai_configured"] is False

    response = client.post(
        "/api/extract",
        files=[("files", ("page-1.jpg", sample_jpeg(), "image/jpeg"))],
    )
    assert response.status_code == 503


def test_invalid_ai_provider_is_reported_in_health(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "invalid-provider")
    payload = client.get("/api/health").json()
    assert payload["ai_configured"] is False
    assert payload["model"] is None
    assert "error" in payload


def test_zai_provider_configuration(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "zai")
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-key")
    payload = client.get("/api/health").json()
    assert payload["ai_provider"] == "zai"
    assert payload["ai_configured"] is True
    assert payload["model"] == "glm-4.6v-flash"
    assert payload["single_pass"] is True

    monkeypatch.setenv("ZAI_API_KEY", "")
    assert client.get("/api/health").json()["ai_configured"] is False


def test_gemini_provider_configuration(client, monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    payload = client.get("/api/health").json()
    assert payload["ai_provider"] == "gemini"
    assert payload["ai_configured"] is True
    assert payload["model"] == "gemini-2.5-flash"
    assert payload["single_pass"] is True

    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert client.get("/api/health").json()["ai_configured"] is False


def test_transparent_png_is_composited_on_white():
    rgba = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
    buf = io.BytesIO()
    rgba.save(buf, format="PNG")
    encoded, mime = normalize_image(buf.getvalue())
    assert mime == "image/jpeg"
    result = Image.open(io.BytesIO(base64.b64decode(encoded)))
    r, g, b = result.getpixel((10, 10))
    assert r > 240 and g > 240 and b > 240
