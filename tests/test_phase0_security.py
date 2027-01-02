"""Phase 0 security & integrity regression tests."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.requests import Request

from backend import auth, config, csv_engine, db, pipeline, sync_vault
from backend.ai_client import AIExtractionError
from backend.app import app
from test_pipeline import FAKE_CFG, FakeAIClient, TEST_PASSWORD, admin_client, client, isolated_env, make_jpeg


def _make_req(headers: dict[str, str], host: str = "app.local") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/logout",
        "headers": [(k.lower().encode(), v.encode()) for k, v in [("host", host), *headers.items()]],
        "client": ("10.0.0.1", 12345),
    }
    return Request(scope)


def test_operator_cannot_modify_shared_suppliers_templates_or_layouts(client, admin_client):
    sup = admin_client.post("/api/suppliers", json={"name": "Shared Pharma", "gstin": "27AACCH1407M1ZN"}).json()
    tpl = admin_client.post(
        "/api/templates/upload",
        files={"file": ("shared.csv", b"Invoice number,Item_Name\n", "text/csv")},
    ).json()
    fp = "a" * 64
    with db.get_conn(write=True) as conn:
        conn.execute(
            "INSERT INTO invoice_layouts (gstin, fingerprint, titles, mapping, confirmed_by, updated_at) VALUES (?, ?, ?, ?, 'admin', ?)",
            ("27AACCH1407M1ZN", fp, '["Item"]', '["item_name"]', db.utc_now()),
        )

    # Operators may read shared resources.
    assert client.get("/api/suppliers").status_code == 200
    assert client.get("/api/templates").status_code == 200
    assert client.get("/api/layouts").status_code == 200

    # Operators may NOT write shared resources.
    assert client.post("/api/suppliers", json={"name": "Evil Co"}).status_code == 403
    assert client.put(f"/api/suppliers/{sup['id']}", json={"name": "Hacked"}).status_code == 403
    assert client.delete(f"/api/suppliers/{sup['id']}").status_code == 403
    assert client.post("/api/templates/upload", files={"file": ("op.csv", b"A,B\n", "text/csv")}).status_code == 403
    assert client.put(f"/api/templates/{tpl['id']}", json={"mapping": {"Invoice number": "blank"}}).status_code == 403
    assert client.delete(f"/api/templates/{tpl['id']}").status_code == 403
    assert client.put(f"/api/layouts/27AACCH1407M1ZN/{fp}", json={"keys": ["item_name"]}).status_code == 403
    assert client.delete(f"/api/layouts/27AACCH1407M1ZN/{fp}").status_code == 403

    # Operator layout remember=True is rejected; remember=False still works on own invoice.
    sid, _ = pipeline.create_session_with_photos(files=[("p.jpg", "image/jpeg", make_jpeg(marker=1))], created_by="tester")
    grid = {
        "doc_type": "invoice_header", "page_number": "1/1",
        "header": {"supplier_name": "Shared Pharma", "supplier_gstin": "27AACCH1407M1ZN", "invoice_number": "OP/1", "invoice_date": "01/01/2026", "invoice_total": "100.00", "taxable_total": "100.00"},
        "table_headers": ["Description", "Batch", "Qty", "Net"],
        "rows": [["Med", "B1", "2", "100.00"]],
    }
    grp = pipeline.classify_and_group_session(
        sid, ai_client=FakeAIClient(lambda *_: grid), ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True
    )["groups"][0]
    page = grp["pages"][0]
    layout = page["identity"]["layout"]
    url = f"/api/groups/{grp['id']}/layouts/{page['id']}"
    assert client.put(url, json={"fingerprint": layout["fingerprint"], "keys": layout["keys"], "remember": True, "updated_at": grp["updated_at"]}).status_code == 403
    assert client.put(url, json={"fingerprint": layout["fingerprint"], "keys": layout["keys"], "remember": False, "updated_at": grp["updated_at"]}).status_code == 200

    # Operator approving own bill with remember_supplier=True still succeeds without modifying shared suppliers.
    for iss in client.get(f"/api/groups/{grp['id']}").json()["issues"]:
        if not iss["acknowledged"]:
            client.post(f"/api/issues/{iss['id']}/acknowledge")
    appr = client.post(f"/api/groups/{grp['id']}/approve", json={"remember_supplier": True})
    assert appr.status_code == 200
    assert appr.json()["learned"]["learned"] is False
    assert admin_client.get("/api/suppliers").json()["suppliers"][0]["corrections"] == []


def test_sync_restore_blocks_shared_poisoning_approval_forgery_and_future_ts(client, admin_client):
    sup = admin_client.post(
        "/api/suppliers",
        json={"name": "Clean Supplier", "gstin": "27AACCH1407M1ZN", "product_code_map": {"med": "GOOD"}},
    ).json()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT INTO scan_sessions (id, created_by, status, title, photo_count, created_at, updated_at) VALUES ('ses_adm', 'admin', 'completed', 'Admin', 1, ?, ?)", (now, now))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_adm', 'ses_adm', 'Admin Bill', 'review', 0, ?, ?)", (now, now))
        conn.execute("INSERT INTO medicine_items (id, group_id, item_name, row_status, updated_at) VALUES ('itm_adm', 'grp_adm', 'Secret Med', 'review', ?)", (now,))

    poison = {
        "schema_version": 1,
        "suppliers": [{
            "id": sup["id"], "name": "Poisoned", "gstin": "27AACCH1407M1ZN",
            "product_code_map_json": '{"med":"EVIL"}', "updated_at": "2099-01-01T00:00:00+00:00",
        }],
        "templates": [{
            "id": "tpl_evil", "name": "Evil", "headers_json": '["A","B"]', "mapping_json": '{"A":"blank"}',
            "is_default": 1, "updated_at": "2099-01-01T00:00:00+00:00",
        }],
        "layouts": [{
            "gstin": "27AACCH1407M1ZN", "fingerprint": "b" * 64, "titles": '["A"]', "mapping": '["item_name"]',
            "confirmed_by": "admin", "updated_at": "2099-01-01T00:00:00+00:00",
        }],
        "sessions": [{"id": "ses_op", "created_by": "tester", "status": "completed", "updated_at": now}],
        "groups": [{"id": "grp_op", "session_id": "ses_op", "label": "Forged", "status": "approved", "updated_at": now}],
        "headers": [{"group_id": "grp_op", "supplier_name": "Bad", "invoice_number": "F/1", "updated_at": now}],
        "items": [{"id": "itm_op", "group_id": "grp_op", "item_name": "X", "paid_quantity": "bad", "duplicate_of_item_id": "itm_adm", "updated_at": now}],
        "issues": [{"id": "iss_blk", "group_id": "grp_op", "item_id": "itm_op", "code": "INVALID_NUMBER", "severity": "error", "category": "financial", "message": "Bad num", "acknowledged": 1, "acknowledged_by": "admin", "created_at": now}],
        "approvals": [{"id": "apr_fake", "group_id": "grp_op", "approved_by": "admin", "status": "approved", "created_at": now}],
    }
    res = client.post("/api/sync/restore", json=poison)
    assert res.status_code == 200, res.text
    assert res.json()["skipped_shared"] == 3

    # Shared tables untouched.
    assert admin_client.get("/api/suppliers").json()["suppliers"][0]["name"] == "Clean Supplier"
    assert all(t["id"] != "tpl_evil" for t in admin_client.get("/api/templates").json()["templates"])
    assert admin_client.get("/api/layouts").json()["layouts"] == []

    # Forged approval downgraded, fake admin approval dropped, blocking ack cleared, cross-user dup link denied.
    with db.get_conn() as conn:
        grp = conn.execute("SELECT status FROM invoice_groups WHERE id='grp_op'").fetchone()
        item = conn.execute("SELECT duplicate_of_item_id FROM medicine_items WHERE id='itm_op'").fetchone()
        aprs = conn.execute("SELECT * FROM approval_records WHERE group_id='grp_op'").fetchall()
        blk = conn.execute("SELECT acknowledged FROM validation_issues WHERE group_id='grp_op' AND code='INVALID_NUMBER'").fetchall()
    assert grp["status"] == "error"
    assert item["duplicate_of_item_id"] is None
    assert aprs == []
    assert all(r["acknowledged"] == 0 for r in blk)

    # Even admin future timestamp (2099) must NOT overwrite an existing supplier row,
    # and timezone-aware comparison handles Z vs fractional UTC properly.
    older = {"updated_at": "2027-01-01T10:00:00.500000+00:00"}
    assert sync_vault._parse_iso_ts("2027-01-01T10:00:00Z") < sync_vault._parse_iso_ts(older["updated_at"])
    admin_future = {"schema_version": 1, "suppliers": [{
        "id": sup["id"], "name": "Future Clobber", "gstin": "27AACCH1407M1ZN",
        "updated_at": "2099-01-01T00:00:00+00:00",
    }]}
    admin_client.post("/api/sync/restore", json=admin_future)
    assert admin_client.get("/api/suppliers").json()["suppliers"][0]["name"] == "Clean Supplier"


def test_sync_restore_keeps_single_default_template(admin_client):
    now = db.utc_now()
    snap = {
        "schema_version": 1,
        "templates": [{
            "id": "tpl_new_def", "name": "New Default", "headers_json": '["A","B"]',
            "mapping_json": '{"A":"blank","B":"blank"}', "is_default": 1, "created_at": now, "updated_at": now,
        }],
    }
    assert admin_client.post("/api/sync/restore", json=snap).status_code == 200
    defaults = [t["id"] for t in admin_client.get("/api/templates").json()["templates"] if t["is_default"]]
    assert defaults == ["tpl_new_def"]


def test_auth_session_hashing_revocation_demotion_and_csrf_hardening(isolated_env, monkeypatch, tmp_path):
    users = {
        "admin": {"hash": auth.hash_password(TEST_PASSWORD), "name": "Admin", "role": "admin"},
    }
    monkeypatch.setenv("AUTH_USERS_JSON", json.dumps(users))
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).status_code == 200
    raw_sid = c.cookies.get(auth.SESSION_COOKIE_NAME)
    with db.get_conn() as conn:
        assert conn.execute("SELECT 1 FROM auth_sessions WHERE sid=?", (raw_sid,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM auth_sessions WHERE sid=?", (auth._hash_sid(raw_sid),)).fetchone() is not None

    # DB backup strips all auth_sessions rows.
    backup = c.get("/api/backup/db")
    assert backup.status_code == 200
    snap_path = tmp_path / "b.db"
    snap_path.write_bytes(backup.content)
    with sqlite3.connect(snap_path) as sconn:
        assert sconn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0

    # Immediate role downgrade takes effect without waiting for TTL.
    demoted = {"admin": {**users["admin"], "role": "operator"}}
    monkeypatch.setenv("AUTH_USERS_JSON", json.dumps(demoted))
    assert c.get("/api/backup/db").status_code == 403

    # Password rotation revokes session immediately.
    rotated = {"admin": {"hash": auth.hash_password("Brand-New-Password!99"), "name": "Admin", "role": "admin"}}
    monkeypatch.setenv("AUTH_USERS_JSON", json.dumps(rotated))
    assert c.get("/api/auth/me").status_code == 401

    # verify_same_origin ignores spoofed X-Forwarded-Host when TRUST_PROXY_HEADERS is false
    # and rejects Sec-Fetch-Site: cross-site.
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    spoofed = _make_req({"Origin": "https://evil.example", "X-Forwarded-Host": "evil.example"})
    try:
        auth.verify_same_origin(spoofed)
        raise AssertionError("Expected 403 for spoofed X-Forwarded-Host")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 403

    cross_site = _make_req({"Sec-Fetch-Site": "cross-site"})
    try:
        auth.verify_same_origin(cross_site)
        raise AssertionError("Expected 403 for cross-site Sec-Fetch-Site")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 403


def test_acknowledge_cancelled_blocked_csv_guards_and_failed_batch_metadata(client, admin_client):
    # Duplicate template headers rejected on upload.
    dup_res = admin_client.post(
        "/api/templates/upload",
        files={"file": ("dup.csv", b"Invoice number,Tax,Tax\n", "text/csv")},
    )
    assert dup_res.status_code == 400
    assert "duplicate" in dup_res.json()["detail"].lower()

    # Small round_off matching a small tax total is preserved; large copied tax total is still blanked.
    assert csv_engine._get_field_value("header.round_off", {"round_off": "0.50", "cgst_total": "0.50"}, {"id": "1"}, {}) == "0.50"
    assert csv_engine._get_field_value("header.round_off", {"round_off": "334.89", "cgst_total": "334.89"}, {"id": "1"}, {}) == ""

    # Failed batch persists provider and model instead of NULL.
    sid, _ = pipeline.create_session_with_photos(files=[("p.jpg", "image/jpeg", make_jpeg(marker=77))], created_by="tester")
    pipeline.classify_and_group_session(
        sid,
        ai_client=FakeAIClient(lambda *_: {"pages": [{"photo_index": 1, "doc_type": "invoice_header", "supplier_name": "X", "invoice_number": "1"}]}),
        ai_cfg=FAKE_CFG,
    )
    pipeline.extract_session(
        sid,
        ai_client=FakeAIClient(lambda *_: AIExtractionError("simulated failure", retryable=False)),
        ai_cfg=dict(FAKE_CFG, provider="gemini", model="gemini-2.5-flash"),
    )
    with db.get_conn() as conn:
        batch = conn.execute(
            "SELECT b.status, b.provider, b.model FROM extraction_batches b JOIN invoice_groups g ON g.id=b.group_id WHERE g.session_id=?",
            (sid,),
        ).fetchone()
    assert (batch["status"], batch["provider"], batch["model"]) == ("failed", "gemini", "gemini-2.5-flash")

    # Cannot acknowledge issue on a cancelled group.
    with db.get_conn(write=True) as conn:
        gid = conn.execute("SELECT id FROM invoice_groups WHERE session_id=?", (sid,)).fetchone()["id"]
        conn.execute("UPDATE invoice_groups SET status='cancelled' WHERE id=?", (gid,))
        iss_id = conn.execute("SELECT id FROM validation_issues WHERE group_id=? LIMIT 1", (gid,)).fetchone()["id"]
    assert client.post(f"/api/issues/{iss_id}/acknowledge").status_code == 409

    # render.yaml sets TRUST_PROXY_HEADERS and /api/health reports APP_VERSION.
    assert "TRUST_PROXY_HEADERS" in Path("render.yaml").read_text(encoding="utf-8")
    assert client.get("/api/health").json()["version"] == config.APP_VERSION

