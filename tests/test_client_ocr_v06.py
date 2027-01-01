from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend import app as app_mod
from backend import auth, config, db, pipeline
from backend.ocr.base import NullOcrEngine


def _make_jpeg_bytes(color=(255, 255, 255), size=(400, 600)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _setup_test_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "mediflow_v06_test.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "PHOTOS_DIR", tmp_path / "photos")
    monkeypatch.setattr(config, "ORIGINALS_DIR", tmp_path / "photos" / "originals")
    monkeypatch.setattr(config, "ENHANCED_DIR", tmp_path / "photos" / "enhanced")
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    config.ensure_data_dirs()
    db.init_db()

    pw_admin = auth.hash_password("AdminPass1!")
    pw_op = auth.hash_password("OpPass1!")
    users = {
        "admin": {"hash": pw_admin, "role": "admin"},
        "op1": {"hash": pw_op, "role": "operator"},
        "op2": {"hash": pw_op, "role": "operator"},
    }
    monkeypatch.setenv("AUTH_USERS_JSON", json.dumps(users))
    auth._sessions.clear()


def _login(client: TestClient, username: str, password: str):
    r = client.post("/api/auth/login", json={"username": username, "password": password}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200, r.text


def _sample_ocr_payload(sha: str, order: int = 1, invoice_line: str = "Invoice No.: ZIPU019157/29"):
    return {
        "results": [
            {
                "upload_order": order,
                "image_sha256": sha,
                "engine": "paddleocr-js",
                "model_version": "PP-OCRv5-mobile-en-v1",
                "det_model": "PP-OCRv5_mobile_det",
                "rec_model": "en_PP-OCRv5_mobile_rec",
                "coordinate_system": "xyxy_pixel_top_left",
                "width": 400,
                "height": 600,
                "orig_width": 400,
                "orig_height": 600,
                "lines": [
                    {
                        "text": invoice_line,
                        "confidence": 0.97,
                        "poly": [[20, 30], [320, 30], [320, 55], [20, 55]],
                        "orig_poly": [[20, 30], [320, 30], [320, 55], [20, 55]],
                        "bbox": [20, 30, 320, 55],
                        "orig_bbox": [20, 30, 320, 55],
                    }
                ],
                "metrics": {"det_ms": 120, "rec_ms": 80, "total_ms": 200, "detected_boxes": 1, "recognized_count": 1},
                "runtime": {"requested_backend": "wasm", "det_provider": "wasm", "rec_provider": "wasm"},
            }
        ]
    }


def test_client_ocr_ingestion_security_hash_and_idempotency(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    img_bytes = _make_jpeg_bytes()
    sha = hashlib.sha256(img_bytes).hexdigest()

    client = TestClient(app_mod.app)
    # 1. Unauthenticated rejected
    r_unauth = client.post("/api/sessions/fake/ocr-results", json=_sample_ocr_payload(sha))
    assert r_unauth.status_code == 401

    # 2. Create session as op1 with auto_process=false
    _login(client, "op1", "OpPass1!")
    r_ses = client.post(
        "/api/sessions",
        files=[("files", ("bill.jpg", img_bytes, "image/jpeg"))],
        data={"auto_process": "false"},
        headers={"Origin": "http://testserver"},
    )
    assert r_ses.status_code == 200, r_ses.text
    ses_id = r_ses.json()["id"]

    # 3. Wrong image hash rejected (409)
    r_bad_hash = client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=_sample_ocr_payload("0" * 64),
        headers={"Origin": "http://testserver"},
    )
    assert r_bad_hash.status_code == 409

    # 4. Out-of-bounds bbox rejected (400)
    bad_bbox = _sample_ocr_payload(sha)
    bad_bbox["results"][0]["lines"][0]["bbox"] = [20, 30, 999, 55]
    r_bad_bbox = client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=bad_bbox,
        headers={"Origin": "http://testserver"},
    )
    assert r_bad_bbox.status_code == 400

    # 5. Valid submission succeeds and is idempotent
    r_ok1 = client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=_sample_ocr_payload(sha),
        headers={"Origin": "http://testserver"},
    )
    r_ok2 = client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=_sample_ocr_payload(sha),
        headers={"Origin": "http://testserver"},
    )
    assert r_ok1.status_code == 200 and r_ok1.json()["saved"] == 1
    assert r_ok2.status_code == 200 and r_ok2.json()["matched_photo_ids"] == r_ok1.json()["matched_photo_ids"]

    with db.get_conn() as conn:
        rows = conn.execute("SELECT photo_id, engine FROM ocr_cache").fetchall()
        assert len(rows) == 1
        assert rows[0]["engine"] == "paddleocr-js"

    # 6. Different operator cannot overwrite op1's session OCR results (403)
    client.post("/api/auth/logout", headers={"Origin": "http://testserver"})
    _login(client, "op2", "OpPass1!")
    r_forbidden = client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=_sample_ocr_payload(sha),
        headers={"Origin": "http://testserver"},
    )
    assert r_forbidden.status_code == 403


def test_pipeline_uses_client_paddleocr_and_bypasses_tesseract(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    img_bytes = _make_jpeg_bytes()
    sha = hashlib.sha256(img_bytes).hexdigest()

    ses_id, _ = pipeline.create_session_with_photos(
        files=[("inv.jpg", "image/jpeg", img_bytes)],
        created_by="op1",
    )
    client = TestClient(app_mod.app)
    _login(client, "op1", "OpPass1!")
    assert client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=_sample_ocr_payload(sha, invoice_line="Invoice No.: ZIPU019157/29"),
        headers={"Origin": "http://testserver"},
    ).status_code == 200

    # Create a group with Vision header missing the slash to test OCR_AI_CONFLICT.
    with db.get_conn(write=True) as conn:
        photo_id = conn.execute("SELECT id FROM uploaded_photos WHERE session_id=?", (ses_id,)).fetchone()["id"]
        gid = db.new_id("grp")
        now = db.utc_now()
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, grouping_confidence, grouping_reason, is_non_invoice, missing_pages_json, created_at, updated_at) VALUES (?, ?, 'Zuventus', 'review', 1.0, 'test', 0, '[]', ?, ?)",
            (gid, ses_id, now, now),
        )
        conn.execute(
            "INSERT INTO invoice_headers (group_id, invoice_number, confidence_json, source_pages_json, updated_at) VALUES (?, 'ZIPU01915729', '{}', '[]', ?)",
            (gid, now),
        )
        conn.execute(
            "INSERT INTO invoice_pages (id, group_id, photo_id, page_order, role) VALUES (?, ?, ?, 1, 'invoice_page')",
            (db.new_id("ipg"), gid, photo_id),
        )

    # Spy server OCR engine must NOT be called when valid client PaddleOCR exists!
    class _SpyServerOcr(NullOcrEngine):
        name = "tesseract"
        called = False

        def available(self) -> bool:
            return True

        def recognize_image(self, image_path, *, page_number=1, orig_size=None):
            self.called = True
            raise AssertionError("Server Tesseract should be bypassed when client PaddleOCR is cached!")

    spy = _SpyServerOcr()
    summary = pipeline.run_ocr_stage_for_group(gid, ocr_engine=spy)
    assert not spy.called
    assert summary["engine"] == "paddleocr-js"
    assert summary["bypassed_server_ocr"] == 1
    assert summary["conflicts"] >= 1

    # Also works when server OCR adapter is completely unavailable (NullOcrEngine).
    summary2 = pipeline.run_ocr_stage_for_group(gid, ocr_engine=NullOcrEngine())
    assert summary2["engine"] == "paddleocr-js"
    assert summary2["bypassed_server_ocr"] == 1

    with db.get_conn() as conn:
        conflicts = conn.execute(
            "SELECT code, field, message FROM validation_issues WHERE group_id=? AND code='OCR_AI_CONFLICT'",
            (gid,),
        ).fetchall()
        assert len(conflicts) == 1
        assert "ZIPU019157/29" in conflicts[0]["message"]


def test_csp_and_ocr_dist_static_routes(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    client = TestClient(app_mod.app)
    _login(client, "admin", "AdminPass1!")

    r = client.get("/static/ocr-dist/paddle-client.js")
    assert r.status_code == 200
    assert "javascript" in r.headers.get("content-type", "")

    csp = r.headers.get("content-security-policy", "")
    assert "'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    assert "worker-src 'self' blob:" in csp
    assert "https://paddle-model-ecology.bj.bcebos.com" in csp
    assert "connect-src *" not in csp

    # Follow the entry the phone actually imports, not the legacy fixed path.
    import hashlib
    runtime = client.get("/static/ocr-dist/runtime.json")
    assert runtime.status_code == 200
    assert "no-store" in runtime.headers["cache-control"]
    version = runtime.json()["version"]
    entry = client.get(f"/static/ocr-dist/paddle-client-{version}.js")
    assert entry.status_code == 200
    assert hashlib.sha256(entry.content).hexdigest()[:16] == version
    assert entry.content == r.content
    assert "no-store" in r.headers["cache-control"]
    worker_url = "/static/ocr-dist/assets/" + runtime.json()["worker"]
    assert worker_url in entry.text
    worker_response = client.get(worker_url)
    assert worker_response.status_code == 200
    assert worker_response.headers["content-security-policy"] == csp
    assert "immutable" in worker_response.headers["cache-control"]

    # Confirm the built worker bundle contains ZERO eval() / new Function() calls.
    import re
    for js_file in (Path(app_mod.FRONTEND) / "ocr-dist").rglob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        assert not re.search(r"(?:new\s+Function|\beval)\s*\(", src), f"Found dynamic eval in {js_file}"

    r_wasm = client.get("/static/ocr-dist/ort/ort-wasm-simd-threaded.wasm")
    assert r_wasm.status_code == 200
    assert "application/wasm" in r_wasm.headers.get("content-type", "")

    r_trav = client.get("/static/ocr-dist/..%2F..%2F.env")
    assert r_trav.status_code in (400, 404)


def test_backup_requires_admin_role(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    client = TestClient(app_mod.app)

    _login(client, "op1", "OpPass1!")
    r_op = client.get("/api/backup/db")
    assert r_op.status_code == 403

    client.post("/api/auth/logout", headers={"Origin": "http://testserver"})
    _login(client, "admin", "AdminPass1!")
    r_admin = client.get("/api/backup/db")
    assert r_admin.status_code == 200
    assert r_admin.content.startswith(b"SQLite format 3")


def test_verify_evidence_reuses_client_ocr_and_preserves_corrections(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    img_bytes = _make_jpeg_bytes(size=(800, 1200))
    sha = hashlib.sha256(img_bytes).hexdigest()

    ses_id, _ = pipeline.create_session_with_photos(
        files=[("inv.jpg", "image/jpeg", img_bytes)],
        created_by="op1",
    )
    client = TestClient(app_mod.app)
    _login(client, "op1", "OpPass1!")
    # Submit client OCR at half resolution (400x600) for an 800x1200 image.
    payload = _sample_ocr_payload(sha, invoice_line="Invoice No.: ZIPU019157/29")
    payload["results"][0].update(orig_width=800, orig_height=1200)
    line = payload["results"][0]["lines"][0]
    line.update(orig_bbox=[40, 60, 640, 110], orig_poly=[[x*2, y*2] for x,y in line["poly"]])
    assert client.post(
        f"/api/sessions/{ses_id}/ocr-results",
        json=payload,
        headers={"Origin": "http://testserver"},
    ).status_code == 200

    with db.get_conn(write=True) as conn:
        photo_id = conn.execute("SELECT id FROM uploaded_photos WHERE session_id=?", (ses_id,)).fetchone()["id"]
        gid = db.new_id("grp")
        now = db.utc_now()
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, grouping_confidence, grouping_reason, is_non_invoice, missing_pages_json, created_at, updated_at) VALUES (?, ?, 'Zuventus', 'review', 1.0, 'test', 0, '[]', ?, ?)",
            (gid, ses_id, now, now),
        )
        conn.execute(
            "INSERT INTO invoice_headers (group_id, invoice_number, confidence_json, source_pages_json, updated_at) VALUES (?, 'ZIPU01915729', '{}', '[]', ?)",
            (gid, now),
        )
        conn.execute(
            "INSERT INTO invoice_pages (id, group_id, photo_id, page_order, role) VALUES (?, ?, ?, 1, 'invoice_page')",
            (db.new_id("ipg"), gid, photo_id),
        )
        # Operator already manually corrected and confirmed invoice_number.
        conn.execute(
            """
            INSERT INTO critical_field_evidence
            (id, group_id, item_id, field_name, raw_value, corrected_value, corrected_by, corrected_at, status, confirmed, confirmed_by, confirmed_at, updated_at)
            VALUES ('cfe_test', ?, NULL, 'invoice_number', 'ZIPU019157/29-MAN', 'ZIPU019157/29-MAN', 'op1', ?, 'verified', 1, 'op1', ?, ?)
            """,
            (gid, now, now, now),
        )

    r_verify = client.post(f"/api/groups/{gid}/evidence/verify", headers={"Origin": "http://testserver"})
    assert r_verify.status_code == 200, r_verify.text
    body = r_verify.json()
    assert body["ocr_summary"]["engine"] == "paddleocr-js"
    assert body["ocr_summary"]["bypassed_server_ocr"] == 1
    inv_ev = next(e for e in body["evidence"] if e["field_name"] == "invoice_number")
    # Operator correction & confirmed status MUST survive re-verification.
    assert inv_ev["raw_value"] == "ZIPU019157/29-MAN"
    assert inv_ev["confirmed"] is True
    # Bbox must be scaled up to actual stored image width/height (2x from 400x600 -> 800x1200).
    assert inv_ev["source_bbox"] == [40, 60, 640, 110]


def test_delete_session_removes_crop_files(tmp_path, monkeypatch):
    _setup_test_env(tmp_path, monkeypatch)
    img_bytes = _make_jpeg_bytes()
    ses_id, _ = pipeline.create_session_with_photos(files=[("inv.jpg", "image/jpeg", img_bytes)], created_by="admin")
    crop_file = tmp_path / "photos" / "crops" / "test_crop.jpg"
    crop_file.parent.mkdir(parents=True, exist_ok=True)
    crop_file.write_bytes(b"crop")

    with db.get_conn(write=True) as conn:
        gid = db.new_id("grp")
        now = db.utc_now()
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, grouping_confidence, grouping_reason, is_non_invoice, missing_pages_json, created_at, updated_at) VALUES (?, ?, 'G', 'review', 1.0, 't', 0, '[]', ?, ?)",
            (gid, ses_id, now, now),
        )
        conn.execute(
            "INSERT INTO critical_field_evidence (id, group_id, field_name, crop_path, status, updated_at) VALUES ('cfe_del', ?, 'invoice_number', ?, 'review', ?)",
            (gid, str(crop_file), now),
        )

    client = TestClient(app_mod.app)
    _login(client, "admin", "AdminPass1!")
    assert client.delete(f"/api/sessions/{ses_id}", headers={"Origin": "http://testserver"}).status_code == 200
    assert not crop_file.exists()
