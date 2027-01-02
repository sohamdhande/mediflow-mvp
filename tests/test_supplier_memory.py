"""End-to-end tests for automatic supplier recognition and approval-time learning."""
from __future__ import annotations

import csv
import io

from backend import db, pipeline
from test_pipeline import FAKE_CFG, FakeAIClient, admin_client, client, isolated_env, make_jpeg


def _grid_bill(inv_no: str, *, gstin: str | None = "27AACCH1407M1ZN", name: str = "HBC Lifesciences Pvt. Ltd.", rows=None):
    return {
        "doc_type": "invoice_header",
        "page_number": "1/1",
        "header": {
            "supplier_name": name,
            "supplier_gstin": gstin,
            "invoice_number": inv_no,
            "invoice_date": "02/01/2027",
            "taxable_total": "200.00",
            "invoice_total": "200.00",
        },
        "table_headers": ["Description", "Batch", "Expiry", "HSN", "Qty", "MRP", "PTR", "Billing Rate", "Taxable"],
        "rows": rows or [
            ["Med Alpha", "B101", "08/2028", "30049099", "1", "150.00", "110.00", "100.00", "100.00"],
            ["Med Beta", "B102", "09/2028", "30049079", "1", "150.00", "110.00", "100.00", "100.00"],
        ],
        "printed_row_count": 2,
    }


def _scan(grid, marker=1, *, created_by="admin"):
    sid, _ = pipeline.create_session_with_photos(
        files=[(f"p{marker}.jpg", "image/jpeg", make_jpeg(marker=marker))], created_by=created_by
    )
    res = pipeline.classify_and_group_session(
        sid, ai_client=FakeAIClient(lambda *_: grid), ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True
    )
    return res["groups"][0]


def test_learn_on_first_bill_and_auto_apply_on_repeat_bill(admin_client):
    # Upload a non-default CSV template so we prove the chosen template is remembered.
    tpl = admin_client.post(
        "/api/templates/upload",
        files={"file": ("hbc_custom.csv", b"Invoice number,Item_Code,Item_Name,BatchNo,Qty,Net Amount\n", "text/csv")},
        data={"name": "HBC Custom CSV"},
    ).json()

    # --- Bill #1: brand-new GSTIN ---
    g1 = _scan(_grid_bill("HBC/001"), marker=1)
    assert g1["supplier_memory"]["status"] == "new"
    assert admin_client.patch(f"/api/groups/{g1['id']}/template?template_id={tpl['id']}").status_code == 200
    # Operator enters a real internal code on Med Alpha, and accidentally sets Med Beta code = HSN (blocked by validator).
    admin_client.patch(f"/api/items/{g1['items'][0]['id']}", json={"material_code": "MED-901"})
    admin_client.patch(f"/api/items/{g1['items'][1]['id']}", json={"material_code": "30049079"})
    assert admin_client.post(f"/api/groups/{g1['id']}/approve", json={"notes": "blocked"}).status_code == 409
    # Clear the bogus HSN-as-code, acknowledge any open non-blocking issues, then approve.
    admin_client.patch(f"/api/items/{g1['items'][1]['id']}", json={"material_code": None})
    for iss in admin_client.get(f"/api/groups/{g1['id']}").json()["issues"]:
        if not iss["acknowledged"]:
            admin_client.post(f"/api/issues/{iss['id']}/acknowledge")
    approved = admin_client.post(f"/api/groups/{g1['id']}/approve", json={"notes": "ok"})
    assert approved.status_code == 200, approved.text
    learned = approved.json()["learned"]
    assert learned["learned"] is True
    assert learned["is_new_supplier"] is True
    assert learned["layouts_saved"] == 1
    assert learned["codes_learned"] == 1
    assert learned["saved_template_name"] == "HBC Custom CSV"

    sup = admin_client.get("/api/suppliers").json()["suppliers"][0]
    assert sup["gstin"] == "27AACCH1407M1ZN"
    assert sup["default_template_id"] == tpl["id"]
    assert sup["product_code_map"] == {"med alpha": "MED-901"}
    assert len(sup["corrections"]) == 1

    # --- Bill #2: same GSTIN arrives again ---
    g2 = _scan(_grid_bill("HBC/002"), marker=2)
    assert g2["supplier_memory"]["status"] == "known"
    assert g2["supplier_memory"]["saved_layouts_count"] == 1
    assert g2["supplier_memory"]["saved_codes_count"] == 1
    assert g2["template_id"] == tpl["id"]
    by_name = {it["item_name"]: it for it in g2["items"]}
    # Remembered internal code auto-filled on blank row; nothing invented for Med Beta.
    assert by_name["Med Alpha"]["material_code"] == "MED-901"
    assert by_name["Med Beta"]["material_code"] is None
    assert by_name["Med Alpha"]["batch_number"] == "B101"

    # Export matches the remembered custom template automatically.
    for iss in g2["issues"]:
        if not iss["acknowledged"]:
            admin_client.post(f"/api/issues/{iss['id']}/acknowledge")
    assert admin_client.post(f"/api/groups/{g2['id']}/approve", json={"remember_supplier": False}).status_code == 200
    exp = admin_client.post(f"/api/groups/{g2['id']}/export?format=csv")
    assert exp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(exp.content.decode("utf-8-sig"))))
    assert list(rows[0].keys()) == ["Invoice number", "Item_Code", "Item_Name", "BatchNo", "Qty", "Net Amount"]
    assert rows[0]["Item_Code"] == "MED-901"
    assert rows[1]["Item_Code"] == ""
    # Opt-out approval did not append a second audit entry.
    assert len(admin_client.get("/api/suppliers").json()["suppliers"][0]["corrections"]) == 1


def test_opt_out_and_invalid_gstin_do_not_create_supplier(admin_client):
    g_opt = _scan(_grid_bill("OPT/001", gstin="27AAACM4100C1Z9", name="Macleods Pharma"), marker=3)
    for iss in g_opt["issues"]:
        if not iss["acknowledged"]:
            admin_client.post(f"/api/issues/{iss['id']}/acknowledge")
    res = admin_client.post(f"/api/groups/{g_opt['id']}/approve", json={"remember_supplier": False})
    assert res.status_code == 200
    assert admin_client.get("/api/suppliers").json()["suppliers"] == []

    g_bad = _scan(_grid_bill("BAD/001", gstin="27BADGSTIN00000", name="Unknown Co"), marker=4)
    for iss in g_bad["issues"]:
        if not iss["acknowledged"]:
            admin_client.post(f"/api/issues/{iss['id']}/acknowledge")
    if admin_client.get(f"/api/groups/{g_bad['id']}").json()["counts"]["errors"] == 0:
        res_bad = admin_client.post(f"/api/groups/{g_bad['id']}/approve", json={"remember_supplier": True})
        if res_bad.status_code == 200:
            assert res_bad.json()["learned"]["learned"] is False
    assert admin_client.get("/api/suppliers").json()["suppliers"] == []


def test_blank_gstin_suggests_matching_supplier_without_silent_bind(admin_client):
    tpl = admin_client.post(
        "/api/templates/upload",
        files={"file": ("sup_tpl.csv", b"Invoice number,Item_Code,Item_Name\n", "text/csv")},
        data={"name": "Saved Supplier CSV"},
    ).json()
    sup = admin_client.post(
        "/api/suppliers",
        json={
            "name": "HBC Lifesciences Pvt. Ltd.",
            "gstin": "27AACCH1407M1ZN",
            "default_template_id": tpl["id"],
            "product_code_map": {"med alpha": "SAVED-1"},
        },
    ).json()

    g = _scan(_grid_bill("SUG/001", gstin=None, name="HBC LIFESCIENCES LIMITED"), marker=5)
    assert g["supplier_id"] is None
    assert g["supplier_memory"]["status"] == "suggested"
    assert g["supplier_memory"]["suggestion"]["supplier_id"] == sup["id"]
    assert g["items"][0]["material_code"] is None

    applied = admin_client.post(f"/api/groups/{g['id']}/apply-supplier", json={"supplier_id": sup["id"]})
    assert applied.status_code == 200
    detail = applied.json()
    assert detail["supplier_id"] == sup["id"]
    assert detail["template_id"] == tpl["id"]
    assert detail["supplier_memory"]["status"] == "known"
    assert detail["items"][0]["material_code"] == "SAVED-1"
