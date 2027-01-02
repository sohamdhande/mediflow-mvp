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


def test_persistent_storage_flag_is_fail_safe(client, monkeypatch):
    for raw_val, expected in (
        (None, False),
        ("", False),
        ("true", False),
        ("TRUE", False),
        ("yes", False),
        ("maybe", False),
        ("false", True),
        (" FALSE ", True),
    ):
        if raw_val is None:
            monkeypatch.delenv("MEDIFLOW_TEMPORARY_STORAGE", raising=False)
        else:
            monkeypatch.setenv("MEDIFLOW_TEMPORARY_STORAGE", raw_val)
        health = client.get("/api/health").json()
        assert health["persistent_storage"] is expected, (raw_val, health)
        out = client.post("/api/auth/logout").json()
        assert out["persistent_storage"] is expected, (raw_val, out)
        # Re-authenticate for the next iteration.
        assert client.post("/api/auth/login", json={"username": "tester", "password": TEST_PASSWORD}).status_code == 200


def test_scan_logout_wipe_operator_then_admin_restore(isolated_env, tmp_path, monkeypatch):
    """End-to-end check: scan -> logout (kept) -> full server wipe -> operator login -> admin login."""
    from backend import pipeline
    from test_pipeline import FAKE_CFG, FakeAIClient, make_jpeg

    monkeypatch.setenv("MEDIFLOW_TEMPORARY_STORAGE", "true")
    users = json.dumps({
        "op1": {"hash": hash_password(TEST_PASSWORD), "name": "Operator One", "role": "operator"},
        "admin": {"hash": hash_password(TEST_PASSWORD), "name": "Admin", "role": "admin"},
    })
    monkeypatch.setenv("AUTH_USERS_JSON", users)

    admin_c = TestClient(api_app.app)
    op_c = TestClient(api_app.app)
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).status_code == 200
    assert op_c.post("/api/auth/login", json={"username": "op1", "password": TEST_PASSWORD}).status_code == 200

    # 1. Admin creates shared custom template, supplier profile, and saved layout.
    tpl = admin_c.post(
        "/api/templates/upload",
        files={"file": ("agency.csv", b"Invoice number,Item_Name,Qty,Net Amount\n", "text/csv")},
        data={"name": "Agency Custom"},
    ).json()
    sup = admin_c.post(
        "/api/suppliers",
        json={
            "name": "Sample Pharma",
            "gstin": "27AACCH1407M1ZN",
            "default_template_id": tpl["id"],
            "product_code_map": {"sample med": "CODE123"},
        },
    ).json()
    grid = {
        "doc_type": "invoice_header",
        "page_number": "1/1",
        "header": {
            "supplier_name": "Sample Pharma",
            "supplier_gstin": "27AACCH1407M1ZN",
            "buyer_name": "Test Buyer",
            "invoice_number": "INV/001",
            "invoice_date": "02/01/2027",
            "taxable_total": "100.00",
            "invoice_total": "100.00",
        },
        "table_headers": ["Description", "Batch", "Expiry", "Qty", "Rate", "Net"],
        "rows": [["Sample Med", "B100", "12/2028", "2", "50.00", "100.00"]],
    }

    # 2. Operator uploads a photo and scans in grid mode, saves a layout as admin, approves & exports CSV.
    sid, _ = pipeline.create_session_with_photos(
        files=[("bill_page1.jpg", "image/jpeg", make_jpeg(marker=11))],
        created_by="op1",
    )
    grp = pipeline.classify_and_group_session(
        sid,
        ai_client=FakeAIClient(lambda *_: grid),
        ai_cfg=dict(FAKE_CFG, extraction_mode="grid"),
        read_items=True,
    )["groups"][0]
    gid = grp["id"]
    page = grp["pages"][0]
    layout = page["identity"]["layout"]
    assert admin_c.put(
        f"/api/groups/{gid}/layouts/{page['id']}",
        json={"fingerprint": layout["fingerprint"], "keys": layout["keys"], "remember": True, "updated_at": grp["updated_at"]},
    ).status_code == 200
    assert op_c.get(f"/api/groups/{gid}").status_code == 200
    for iss in op_c.get(f"/api/groups/{gid}").json()["issues"]:
        if not iss["acknowledged"]:
            op_c.post(f"/api/issues/{iss['id']}/acknowledge")
    assert op_c.post(f"/api/groups/{gid}/approve", json={}).status_code == 200
    exp_before = op_c.post(f"/api/groups/{gid}/export?format=csv")
    assert exp_before.status_code == 200

    with db.get_conn() as conn:
        pre = {
            "suppliers": conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0],
            "templates": conn.execute("SELECT COUNT(*) FROM csv_templates").fetchone()[0],
            "layouts": conn.execute("SELECT COUNT(*) FROM invoice_layouts").fetchone()[0],
            "sessions": conn.execute("SELECT COUNT(*) FROM scan_sessions").fetchone()[0],
            "groups": conn.execute("SELECT COUNT(*) FROM invoice_groups").fetchone()[0],
            "items": conn.execute("SELECT COUNT(*) FROM medicine_items").fetchone()[0],
            "approvals": conn.execute("SELECT COUNT(*) FROM approval_records").fetchone()[0],
            "photos": conn.execute("SELECT COUNT(*) FROM uploaded_photos").fetchone()[0],
            "batches": conn.execute("SELECT COUNT(*) FROM extraction_batches").fetchone()[0],
            "ocr_runs": conn.execute("SELECT COUNT(*) FROM ocr_runs").fetchone()[0],
            "row_checks": conn.execute("SELECT COUNT(*) FROM row_checks").fetchone()[0],
            "exports": conn.execute("SELECT COUNT(*) FROM generated_exports").fetchone()[0],
            "invoice_pages": conn.execute("SELECT COUNT(*) FROM invoice_pages").fetchone()[0],
            "evidence": conn.execute("SELECT COUNT(*) FROM critical_field_evidence").fetchone()[0],
            "orig_files": sum(1 for p in config.ORIGINALS_DIR.glob("*") if p.is_file()),
            "enh_files": sum(1 for p in config.ENHANCED_DIR.glob("*") if p.is_file()),
            "export_files": sum(1 for p in config.EXPORTS_DIR.glob("*") if p.is_file()),
            "supplier_id": conn.execute("SELECT supplier_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "template_id": conn.execute("SELECT template_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "group_status": conn.execute("SELECT status FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
        }
    assert pre["photos"] == 1 and pre["orig_files"] == 1 and pre["enh_files"] == 1
    assert pre["batches"] == 1 and pre["exports"] == 1 and pre["export_files"] == 1
    assert pre["layouts"] == 1 and pre["supplier_id"] == sup["id"] and pre["template_id"] == tpl["id"]

    # Snapshots stored in browser IndexedDB (op1 and admin on same browser before wipe).
    op_vault = op_c.get("/api/sync/export").json()
    admin_vault = admin_c.get("/api/sync/export").json()

    # 3. Operator logs out on non-persistent storage: server tells client NOT to delete IndexedDB backup.
    logout_res = op_c.post("/api/auth/logout")
    assert logout_res.status_code == 200
    assert logout_res.json()["persistent_storage"] is False
    assert op_c.get("/api/auth/me").status_code == 401

    # 4. Wipe server database, photos, and exports directories completely.
    wiped_dir = tmp_path / "wiped_server_data"
    for attr, sub in (
        ("DATA_DIR", ""),
        ("DB_PATH", "mediflow.db"),
        ("PHOTOS_DIR", "photos"),
        ("ORIGINALS_DIR", "photos/originals"),
        ("ENHANCED_DIR", "photos/enhanced"),
        ("EXPORTS_DIR", "exports"),
    ):
        monkeypatch.setattr(config, attr, wiped_dir / sub if sub else wiped_dir)
    monkeypatch.setenv("MEDIFLOW_DATA_DIR", str(wiped_dir))
    monkeypatch.setenv("MEDIFLOW_DB_PATH", str(wiped_dir / "mediflow.db"))
    db.init_db()
    reset_auth_state_for_tests()
    assert admin_c.get("/api/auth/me").status_code == 401  # process memory + auth_sessions wiped

    # 5. Log in as operator -> IndexedDB vault auto-restores operator's own data only.
    assert op_c.post("/api/auth/login", json={"username": "op1", "password": TEST_PASSWORD}).status_code == 200
    op_restore = op_c.post("/api/sync/restore", json=op_vault).json()
    assert op_restore["skipped_shared"] == 4  # 1 supplier + 2 templates + 1 layout
    with db.get_conn() as conn:
        after_op = {
            "suppliers": conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0],
            "templates": conn.execute("SELECT COUNT(*) FROM csv_templates").fetchone()[0],
            "layouts": conn.execute("SELECT COUNT(*) FROM invoice_layouts").fetchone()[0],
            "sessions": conn.execute("SELECT COUNT(*) FROM scan_sessions").fetchone()[0],
            "groups": conn.execute("SELECT COUNT(*) FROM invoice_groups").fetchone()[0],
            "items": conn.execute("SELECT COUNT(*) FROM medicine_items").fetchone()[0],
            "approvals": conn.execute("SELECT COUNT(*) FROM approval_records").fetchone()[0],
            "photos": conn.execute("SELECT COUNT(*) FROM uploaded_photos").fetchone()[0],
            "batches": conn.execute("SELECT COUNT(*) FROM extraction_batches").fetchone()[0],
            "ocr_runs": conn.execute("SELECT COUNT(*) FROM ocr_runs").fetchone()[0],
            "row_checks": conn.execute("SELECT COUNT(*) FROM row_checks").fetchone()[0],
            "exports": conn.execute("SELECT COUNT(*) FROM generated_exports").fetchone()[0],
            "invoice_pages": conn.execute("SELECT COUNT(*) FROM invoice_pages").fetchone()[0],
            "evidence": conn.execute("SELECT COUNT(*) FROM critical_field_evidence").fetchone()[0],
            "supplier_id": conn.execute("SELECT supplier_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "template_id": conn.execute("SELECT template_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "group_status": conn.execute("SELECT status FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "source_photo_id": conn.execute("SELECT source_photo_id FROM medicine_items WHERE group_id=?", (gid,)).fetchone()[0],
        }
    assert after_op["suppliers"] == 0 and after_op["layouts"] == 0 and after_op["templates"] == 1  # seeded default only
    assert after_op["sessions"] == 1 and after_op["groups"] == 1 and after_op["items"] == 1
    assert after_op["approvals"] == 1 and after_op["group_status"] == pre["group_status"]
    assert after_op["supplier_id"] is None and after_op["template_id"] is None
    assert after_op["photos"] == 0 and after_op["batches"] == 0 and after_op["exports"] == 0
    assert after_op["ocr_runs"] == 0 and after_op["invoice_pages"] == 0 and after_op["evidence"] == 0
    assert after_op["source_photo_id"] is None
    # Note: syncOnStartup's trailing saveFromServer overwrites op1's browser copy with this stripped server state.
    op_vault_after = op_c.get("/api/sync/export").json()
    assert op_vault_after["suppliers"] == [] and op_vault_after["layouts"] == []
    assert op_vault_after["groups"][0]["supplier_id"] is None

    # 6. Log in as admin -> admin's vault restores shared tables (suppliers/templates/layouts).
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).status_code == 200
    admin_restore = admin_c.post("/api/sync/restore", json=admin_vault).json()
    assert admin_restore["skipped_shared"] == 0
    with db.get_conn() as conn:
        after_admin = {
            "suppliers": conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0],
            "templates": conn.execute("SELECT COUNT(*) FROM csv_templates").fetchone()[0],
            "layouts": conn.execute("SELECT COUNT(*) FROM invoice_layouts").fetchone()[0],
            "sessions": conn.execute("SELECT COUNT(*) FROM scan_sessions").fetchone()[0],
            "groups": conn.execute("SELECT COUNT(*) FROM invoice_groups").fetchone()[0],
            "items": conn.execute("SELECT COUNT(*) FROM medicine_items").fetchone()[0],
            "approvals": conn.execute("SELECT COUNT(*) FROM approval_records").fetchone()[0],
            "photos": conn.execute("SELECT COUNT(*) FROM uploaded_photos").fetchone()[0],
            "batches": conn.execute("SELECT COUNT(*) FROM extraction_batches").fetchone()[0],
            "ocr_runs": conn.execute("SELECT COUNT(*) FROM ocr_runs").fetchone()[0],
            "row_checks": conn.execute("SELECT COUNT(*) FROM row_checks").fetchone()[0],
            "exports": conn.execute("SELECT COUNT(*) FROM generated_exports").fetchone()[0],
            "invoice_pages": conn.execute("SELECT COUNT(*) FROM invoice_pages").fetchone()[0],
            "evidence": conn.execute("SELECT COUNT(*) FROM critical_field_evidence").fetchone()[0],
            "orig_files": sum(1 for p in config.ORIGINALS_DIR.glob("*") if p.is_file()),
            "enh_files": sum(1 for p in config.ENHANCED_DIR.glob("*") if p.is_file()),
            "export_files": sum(1 for p in config.EXPORTS_DIR.glob("*") if p.is_file()),
            "supplier_id": conn.execute("SELECT supplier_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "template_id": conn.execute("SELECT template_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "group_status": conn.execute("SELECT status FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0],
            "item_name": conn.execute("SELECT item_name FROM medicine_items WHERE group_id=?", (gid,)).fetchone()[0],
        }
    assert after_admin["suppliers"] == 1 and after_admin["templates"] == 2 and after_admin["layouts"] == 1
    assert after_admin["sessions"] == 1 and after_admin["groups"] == 1 and after_admin["items"] == 1
    assert after_admin["item_name"] == "Sample Med" and after_admin["approvals"] == 1
    # Because op1 already restored the group at the exact same updated_at, admin restore does not re-link NULL supplier_id/template_id.
    assert after_admin["supplier_id"] is None and after_admin["template_id"] is None
    # Photos, AI batches, and archived export files remain permanently lost.
    assert after_admin["photos"] == 0 and after_admin["orig_files"] == 0 and after_admin["enh_files"] == 0
    assert after_admin["batches"] == 0 and after_admin["exports"] == 0 and after_admin["export_files"] == 0
    assert after_admin["ocr_runs"] == 0 and after_admin["invoice_pages"] == 0 and after_admin["evidence"] == 0
    # Re-exporting CSV from restored structured data still works (using default template because template_id stayed NULL).
    reexport = admin_c.post(f"/api/groups/{gid}/export?format=csv")
    assert reexport.status_code == 200
    assert "INV/001" in reexport.text and "Sample Med" in reexport.text

