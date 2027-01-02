"""Regression tests covering the full backend audit fixes (#1–#18)."""
from __future__ import annotations

import time
from types import SimpleNamespace

from starlette.requests import Request

from backend import app as api_app
from backend import auth, db, einvoice_qr, supplier_memory
from test_pipeline import admin_client, client, isolated_env, make_jpeg


def _make_req(headers: dict[str, str], client_host: str = "10.0.0.1") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (client_host, 12345),
    }
    return Request(scope)


def test_proxy_client_ip_and_rate_limit_bucket_cleanup(monkeypatch):
    auth.reset_auth_state_for_tests()
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    r1 = _make_req({"X-Forwarded-For": "1.1.1.1, 203.0.113.10"})
    r2 = _make_req({"X-Forwarded-For": "203.0.113.20"})
    assert auth._client_ip(r1) == "203.0.113.10"
    assert auth._client_ip(r2) == "203.0.113.20"

    # Populate and expire a bucket; empty keys must be purged.
    auth.record_login_failure(r1, "alice")
    assert ("203.0.113.10", "alice") in auth._failures_user_ip
    old_ts = time.monotonic() - auth.RATE_LIMIT_WINDOW_SECONDS - 10
    auth._failures_user_ip[("203.0.113.10", "alice")][0] = old_ts
    auth._failures_ip["203.0.113.10"][0] = old_ts
    auth.check_rate_limit(r2, "bob")
    assert ("203.0.113.10", "alice") not in auth._failures_user_ip
    assert "203.0.113.10" not in auth._failures_ip


def test_qr_total_negative_round_off_sign_matches():
    header = {"invoice_total": "111855.10", "round_off": "-0.10"}
    pages = [{
        "role": "invoice_page",
        "is_duplicate_of": None,
        "identity": {"einvoice_qr": {"irn": "a" * 64, "invoice_total": "111855.00"}},
    }]
    assert list(einvoice_qr.discrepancies(header, pages, [], complete=True)) == []

    # Genuine mismatch must still fire.
    header_bad = {"invoice_total": "111854.90", "round_off": "-0.10"}
    diffs = list(einvoice_qr.discrepancies(header_bad, pages, [], complete=True))
    assert len(diffs) == 1 and diffs[0][0] == "invoice_total"


def test_partial_supplier_update_preserves_omitted_fields_and_gstin_keeps_template(admin_client):
    tpl = admin_client.post(
        "/api/templates/upload",
        files={"file": ("custom.csv", b"Invoice number,Item_Name\n", "text/csv")},
        data={"name": "Custom Tpl"},
    ).json()
    sup = admin_client.post(
        "/api/suppliers",
        json={
            "name": "HBC Lifesciences",
            "gstin": "27AACCH1407M1ZN",
            "layout_notes": "Keep this note",
            "default_date_format": "DD/MM/YYYY",
            "default_template_id": tpl["id"],
            "product_code_map": {"med a": "CODE-1"},
        },
    ).json()

    # Partial update with only name must NOT wipe omitted fields.
    upd = admin_client.put(f"/api/suppliers/{sup['id']}", json={"name": "HBC Lifesciences Pvt. Ltd."}).json()
    assert upd["layout_notes"] == "Keep this note"
    assert upd["default_date_format"] == "DD/MM/YYYY"
    assert upd["default_template_id"] == tpl["id"]
    assert upd["product_code_map"] == {"med a": "CODE-1"}

    # Editing supplier_gstin on an invoice with a chosen custom template preserves that template when new supplier has no default.
    other = admin_client.post("/api/suppliers", json={"name": "No Default Tpl Co", "gstin": "27AAACM4100C1Z9"}).json()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_t', 'admin', 'completed', ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, template_id, is_non_invoice, created_at, updated_at) VALUES ('grp_t', 'ses_t', 'G', 'review', ?, 0, ?, ?)", (tpl["id"], now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, supplier_name, supplier_gstin, updated_at) VALUES ('grp_t', 'Old', '27AACCH1407M1ZN', ?)", (now,))
    patched = admin_client.patch("/api/groups/grp_t/header", json={"supplier_gstin": other["gstin"]}).json()
    assert patched["supplier_id"] == other["id"]
    assert patched["template_id"] == tpl["id"]


def test_remembered_code_records_provenance_note(isolated_env):
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_p', 'tester', 'completed', ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_p', 'ses_p', 'G', 'review', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO medicine_items (id, group_id, item_name, row_status, updated_at) VALUES ('itm_p', 'grp_p', 'Lipitab 10', 'review', ?)", (now,))
        filled = supplier_memory.apply_remembered_item_codes(conn, {"product_code_map": {"lipitab 10": "L001"}}, "grp_p")
        assert filled == 1
        row = conn.execute("SELECT material_code, row_warnings_json FROM medicine_items WHERE id='itm_p'").fetchone()
    assert row["material_code"] == "L001"
    assert "Item code filled from saved supplier memory." in db.json_loads(row["row_warnings_json"], [])


def test_backup_requires_admin_and_retention_cleans_old_sessions(client, monkeypatch):
    # Test fixture user has operator role by default -> 403; admin -> 200.
    assert client.get("/api/backup/db").status_code == 403

    old_ts = "2020-01-01T00:00:00.000000+00:00"
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, created_at, updated_at) VALUES ('ses_old', 'tester', 'completed', ?, ?)", (old_ts, old_ts))
    monkeypatch.setenv("RETENTION_DAYS", "30")
    api_app._run_retention_cleanup()
    with db.get_conn() as conn:
        assert conn.execute("SELECT 1 FROM scan_sessions WHERE id='ses_old'").fetchone() is None


def test_streaming_upload_route_handles_valid_jpeg(client):
    res = client.post(
        "/api/sessions",
        files=[("files", ("p1.jpg", make_jpeg(marker=1), "image/jpeg"))],
        data={"auto_process": "false"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["photo_count"] == 1


def test_backup_allows_admin_and_auth_session_survives_restart(isolated_env, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from test_pipeline import TEST_PASSWORD
    from backend.auth import hash_password

    admin_users = json.dumps({
        "admin": {"hash": hash_password(TEST_PASSWORD), "name": "Admin", "role": "admin"}
    })
    monkeypatch.setenv("AUTH_USERS_JSON", admin_users)
    c = TestClient(api_app.app)
    assert c.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).status_code == 200
    resp = c.get("/api/backup/db")
    assert resp.status_code == 200
    assert resp.content.startswith(b"SQLite format 3\x00")

    sid = c.cookies.get(auth.SESSION_COOKIE_NAME)
    assert sid
    # Simulate server restart (empty in-memory cache).
    auth._sessions.clear()
    req = _make_req({"cookie": f"{auth.SESSION_COOKIE_NAME}={sid}"})
    assert auth.get_session(req)["username"] == "admin"

    # Throttle skips DB write before LAST_SEEN_FLUSH_SECONDS, then flushes once elapsed.
    sid_hash = auth._hash_sid(sid)
    with db.get_conn() as conn:
        assert conn.execute("SELECT sid FROM auth_sessions WHERE sid = ?", (sid,)).fetchone() is None
        before = conn.execute("SELECT last_seen FROM auth_sessions WHERE sid = ?", (sid_hash,)).fetchone()["last_seen"]
    with auth._lock:
        auth._sessions[sid_hash]["_persisted_at"] = time.time() - auth.LAST_SEEN_FLUSH_SECONDS - 5
    assert auth.get_session(req)["username"] == "admin"
    with db.get_conn() as conn:
        after = conn.execute("SELECT last_seen FROM auth_sessions WHERE sid = ?", (sid_hash,)).fetchone()["last_seen"]
    assert after > before

    # Idle-expired session is evicted from both memory and DB.
    auth._sessions.clear()
    stale = time.time() - auth.SESSION_IDLE_TTL - 5
    with db.get_conn(write=True) as conn:
        conn.execute("UPDATE auth_sessions SET last_seen = ? WHERE sid = ?", (stale, sid_hash))
    assert auth.get_session(req) is None
    with db.get_conn() as conn:
        assert conn.execute("SELECT 1 FROM auth_sessions WHERE sid = ?", (sid_hash,)).fetchone() is None
