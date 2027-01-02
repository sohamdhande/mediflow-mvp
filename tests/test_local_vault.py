"""Tests for data-only phone vault sync & Render Free restart recovery."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from backend import app as api_app
from backend import config, db, sync_vault
from backend.auth import hash_password, reset_auth_state_for_tests
from test_pipeline import TEST_PASSWORD, admin_client, client, isolated_env


def _seed_rich_state(c: TestClient) -> tuple[str, str, str]:
    tpl = c.post(
        "/api/templates/upload",
        files={"file": ("custom.csv", b"Invoice number,Item_Name,Qty,Net Amount\n", "text/csv")},
        data={"name": "Agency Custom"},
    ).json()
    assert c.put(
        "/api/templates/tpl_mankind_default",
        json={
            "name": "Mankind · Customized",
            "mapping": {"Invoice number": "header.invoice_number", "Item_Name": "item.item_name"},
            "is_default": False,
        },
    ).status_code == 200
    sup = c.post(
        "/api/suppliers",
        json={
            "name": "Macleods Pharma",
            "gstin": "27AAACM4100C1Z9",
            "default_template_id": tpl["id"],
            "default_date_format": "DD/MM/YYYY",
            "product_code_map": {"accuzon plus": "FG000258"},
        },
    ).json()
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute(
            "INSERT INTO invoice_layouts (gstin, fingerprint, titles, mapping, confirmed_by, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("27AAACM4100C1Z9", "fp_1", '["Description","Qty"]', '["item_name","paid_quantity"]', "admin", now),
        )
        conn.execute(
            "INSERT INTO scan_sessions (id, created_by, status, title, idempotency_key, photo_count, created_at, updated_at) VALUES ('ses_v1', 'admin', 'completed', 'Session 1', 'idem_1', 2, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, supplier_id, template_id, is_non_invoice, missing_pages_json, created_at, updated_at) VALUES ('grp_v1', 'ses_v1', 'Macleods', 'approved', ?, ?, 0, '[]', ?, ?)",
            (sup["id"], tpl["id"], now, now),
        )
        conn.execute(
            "INSERT INTO invoice_headers (group_id, supplier_name, supplier_gstin, buyer_name, invoice_number, invoice_date, taxable_total, invoice_total, invoice_key, updated_at) VALUES ('grp_v1', 'Macleods Pharma', '27AACCH1407M1ZN', 'Saraswati Medical', '261402128415', '29/12/2026', '2053.08', '2053.08', ?, ?)",
            (db.invoice_key("27AACCH1407M1ZN", "261402128415"), now),
        )
        conn.execute(
            "INSERT INTO medicine_items (id, group_id, source_page, row_number, item_order, material_code, item_name, batch_number, expiry_date, paid_quantity, ptr, billing_rate, taxable_value, net_amount, row_status, updated_at) VALUES ('itm_v1', 'grp_v1', 1, 1, 1, 'FG000258', 'ACCUZON PLUS', 'CSDP26115', '08/2028', '60', '34.22', '34.22', '2053.08', '2053.08', 'verified', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO validation_issues (id, group_id, item_id, code, severity, category, message, acknowledged, created_at) VALUES ('iss_v1', 'grp_v1', 'itm_v1', 'OCR_REVIEW', 'review', 'medicine', 'Checked', 1, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO approval_records (id, group_id, approved_by, status, created_at) VALUES ('apr_v1', 'grp_v1', 'admin', 'approved', ?)",
            (now,),
        )
    return tpl["id"], sup["id"], "grp_v1"


def test_export_wipe_restore_and_csv_export_without_photos(admin_client, tmp_path, monkeypatch):
    tpl_id, sup_id, gid = _seed_rich_state(admin_client)

    status1 = admin_client.get("/api/sync/status").json()
    snap = admin_client.get("/api/sync/export").json()
    assert snap["schema_version"] == 1
    assert snap["items"][0]["source_photo_id"] is None
    assert snap["items"][0]["batch_id"] is None
    assert "original_path" not in json.dumps(snap)

    # Simulate Render Free container wipe -> brand-new empty SQLite database.
    fresh_db = tmp_path / "fresh_after_deploy.db"
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(fresh_db))
    monkeypatch.setattr(config, "DB_PATH", fresh_db)
    db.init_db()

    status2 = admin_client.get("/api/sync/status").json()
    assert status2["vault_id"] != status1["vault_id"]
    assert status2["counts"]["suppliers"] == 0
    assert status2["counts"]["groups"] == 0

    res = admin_client.post("/api/sync/restore", json=snap)
    assert res.status_code == 200, res.text
    assert res.json()["restored"]["suppliers"] == 1
    assert res.json()["restored"]["groups"] == 1
    assert res.json()["restored"]["items"] == 1

    # Customized default template must beat freshly seeded default epoch.
    tpls = {t["id"]: t for t in admin_client.get("/api/templates").json()["templates"]}
    assert tpls["tpl_mankind_default"]["name"] == "Mankind · Customized"
    assert tpl_id in tpls

    # Supplier memory and layout returned intact.
    sups = admin_client.get("/api/suppliers").json()["suppliers"]
    assert sups[0]["id"] == sup_id
    assert sups[0]["product_code_map"] == {"accuzon plus": "FG000258"}
    assert len(admin_client.get("/api/layouts").json()["layouts"]) == 1

    # Restored approved invoice can be inspected AND exported to CSV with zero photos/batches.
    detail = admin_client.get(f"/api/groups/{gid}").json()
    assert detail["pages"] == []
    assert detail["batches"] == []
    assert detail["issues"][0]["acknowledged"] is True
    exp = admin_client.post(f"/api/groups/{gid}/export?format=csv")
    assert exp.status_code == 200, exp.text
    assert "261402128415" in exp.text
    assert "ACCUZON PLUS" in exp.text
    assert "2053.08" in exp.text


def test_restore_keeps_newer_server_data_and_remaps_gstin_conflict(admin_client):
    sup = admin_client.post(
        "/api/suppliers",
        json={"name": "Original Name", "gstin": "27AAACM4100C1Z9"},
    ).json()
    old_snap = admin_client.get("/api/sync/export").json()

    admin_client.put(f"/api/suppliers/{sup['id']}", json={"name": "Newer Name", "gstin": "27AAACM4100C1Z9"})

    # Stale snapshot must NOT revert Newer Name.
    res = admin_client.post("/api/sync/restore", json=old_snap)
    assert res.status_code == 200
    assert admin_client.get("/api/suppliers").json()["suppliers"][0]["name"] == "Newer Name"

    # Same GSTIN under a different supplier id must not fail UNIQUE constraint.
    dup_snap = json.loads(json.dumps(old_snap))
    dup_snap["suppliers"][0]["id"] = "sup_different_id"
    dup_snap["suppliers"][0]["name"] = "Alias"
    dup_snap["templates"].append({
        "id": "tpl_linked",
        "name": "Linked Tpl",
        "supplier_id": "sup_different_id",
        "source_filename": "linked.csv",
        "headers_json": '["Invoice number"]',
        "sample_row_json": "[]",
        "mapping_json": '{"Invoice number":"header.invoice_number"}',
        "date_format": None,
        "encoding": "utf-8-sig",
        "format_options_json": None,
        "is_default": 0,
        "created_at": db.utc_now(),
        "updated_at": db.utc_now(),
    })
    res2 = admin_client.post("/api/sync/restore", json=dup_snap)
    assert res2.status_code == 200, res2.text
    linked = next(t for t in admin_client.get("/api/templates").json()["templates"] if t["id"] == "tpl_linked")
    assert linked["supplier_id"] == sup["id"]


def test_sync_isolation_validation_and_static_route(isolated_env, monkeypatch):
    users = json.dumps({
        "alice": {"hash": hash_password(TEST_PASSWORD), "name": "Alice", "role": "operator"},
        "bob": {"hash": hash_password(TEST_PASSWORD), "name": "Bob", "role": "operator"},
    })
    monkeypatch.setenv("AUTH_USERS_JSON", users)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        conn.execute(
            "INSERT INTO scan_sessions (id, created_by, status, title, photo_count, created_at, updated_at) VALUES ('ses_a', 'alice', 'completed', 'Alice Scan', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO invoice_groups (id, session_id, label, status, is_non_invoice, created_at, updated_at) VALUES ('grp_a', 'ses_a', 'A', 'review', 0, ?, ?)",
            (now, now),
        )

    cb = TestClient(api_app.app)
    assert cb.post("/api/auth/login", json={"username": "bob", "password": TEST_PASSWORD}).status_code == 200
    bob_snap = cb.get("/api/sync/export").json()
    assert bob_snap["sessions"] == []
    assert bob_snap["groups"] == []

    # Bob cannot inject a session owned by Alice.
    bad_owner_snap = {
        "schema_version": 1,
        "sessions": [{"id": "ses_a", "created_by": "alice", "status": "completed", "title": "Tampered", "updated_at": "2099-01-01T00:00:00+00:00"}],
        "groups": [{"id": "grp_a", "session_id": "ses_a", "label": "Tampered", "updated_at": "2099-01-01T00:00:00+00:00"}],
    }
    assert cb.post("/api/sync/restore", json=bad_owner_snap).status_code == 200
    with db.get_conn() as conn:
        assert conn.execute("SELECT title FROM scan_sessions WHERE id='ses_a'").fetchone()["title"] == "Alice Scan"

    # Bad schema version & oversized payload & static route headers.
    assert cb.post("/api/sync/restore", json={"schema_version": 99}).status_code == 400
    monkeypatch.setattr(sync_vault, "MAX_SYNC_BYTES", 32)
    assert cb.post("/api/sync/restore", json={"schema_version": 1, "padding": "x" * 100}).status_code == 413

    js_res = cb.get("/static/local-vault.js")
    assert js_res.status_code == 200
    assert js_res.headers.get("cache-control") == "no-store"
    assert "MediFlowVault" in js_res.text

    # Unauthenticated request is rejected.
    anon = TestClient(api_app.app)
    assert anon.get("/api/sync/export").status_code == 401
    assert anon.get("/static/local-vault.js").status_code == 401

