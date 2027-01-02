"""Tests for automatic heading+value+math column mapping, combined columns, and approval layout saving."""
from __future__ import annotations

import random

from backend import column_mapper as mapper, db, pipeline
from backend.schemas import TableGridResponse
from test_pipeline import FAKE_CFG, FakeAIClient, admin_client, client, isolated_env, make_jpeg


def _grid(headers, rows, *, gstin="27AACCH1407M1ZN", inv_no="INV/100", taxable_total="200.00", invoice_total="210.00"):
    return {
        "doc_type": "invoice_header",
        "page_number": "1/1",
        "header": {
            "supplier_name": "Auto Pharma",
            "supplier_gstin": gstin,
            "buyer_name": "Buyer Store",
            "invoice_number": inv_no,
            "invoice_date": "02/01/2027",
            "taxable_total": taxable_total,
            "invoice_total": invoice_total,
        },
        "table_headers": headers,
        "rows": rows,
    }


def test_no_duplicate_synonyms_in_labels():
    seen: dict[str, str] = {}
    for field, raw_labels in mapper._LABELS.items():
        for label in raw_labels.split("|"):
            assert label not in seen, f"Duplicate synonym {label!r}: {seen[label]} vs {field}"
            seen[label] = field


def test_different_orders_synonyms_and_free_quantity(isolated_env):
    cols = [
        ("Drug Name", "Med A", "Med B", "item_name"),
        ("Lot Number", "LT101", "LT202", "batch_number"),
        ("Best Before", "08/2028", "12/2029", "expiry_date"),
        ("Sal Qty", "4", "2", "paid_quantity"),
        ("Fr Qty", "1", "0", "bonus_quantity"),
        ("Selling Rate", "50.00", "60.00", "billing_rate"),
        ("Basic Amount", "200.00", "120.00", "gross"),
        ("Dis %", "10", "0", "discount_percent"),
        ("Dis Amt", "20.00", "0.00", "discount_amount"),
        ("Net Taxable", "180.00", "120.00", "taxable_value"),
        ("CGST Pct", "2.5", "2.5", "cgst_rate"),
        ("CGST Amt Rs", "4.50", "3.00", "cgst_amount"),
        ("SGST Pct", "2.5", "2.5", "sgst_rate"),
        ("SGST In Rs", "4.50", "3.00", "sgst_amount"),
        ("Final Amount", "189.00", "126.00", "net_amount"),
    ]
    rng = random.Random(42)
    for _ in range(10):
        rng.shuffle(cols)
        headers = [c[0] for c in cols]
        rows = [[c[1] for c in cols], [c[2] for c in cols]]
        grid = TableGridResponse.model_validate(_grid(headers, rows, taxable_total="300.00", invoice_total="315.00"))
        lay = mapper.layout_for(grid)
        assert lay["unresolved"] == [], (headers, lay["keys"])
        parsed = mapper.convert(grid, lay["keys"])
        assert parsed.items[0].paid_quantity == "4"
        assert parsed.items[0].bonus_quantity == "1"
        assert parsed.items[0].batch_number == "LT101"
        assert parsed.items[1].net_amount == "126.00"


def test_combined_mfg_exp_and_qty_free_columns(isolated_env):
    headers = ["Product Name", "Batch", "Mfg/Exp", "Qty+Free", "Rate", "Taxable", "Total"]
    rows = [
        ["Med A", "B101", "02/25 / 03/27", "10+2", "20.00", "200.00", "200.00"],
        ["Med B", "B102", "04-25\n05-28", "5+0", "40.00", "200.00", "200.00"],
        ["Med Bad", "B103", "09/28 / 01/25", "3", "10.00", "30.00", "30.00"],
    ]
    grid = TableGridResponse.model_validate(_grid(headers, rows, taxable_total="430.00", invoice_total="430.00"))
    lay = mapper.layout_for(grid)
    assert lay["unresolved"] == []
    assert "mfg_exp" in lay["keys"] and "qty_free" in lay["keys"]
    parsed = mapper.convert(grid, lay["keys"])
    assert (parsed.items[0].manufacturing_date, parsed.items[0].expiry_date) == ("02/25", "03/27")
    assert (parsed.items[0].paid_quantity, parsed.items[0].bonus_quantity) == ("10", "2")
    assert (parsed.items[1].manufacturing_date, parsed.items[1].expiry_date) == ("04-25", "05-28")
    assert (parsed.items[1].paid_quantity, parsed.items[1].bonus_quantity) == ("5", "0")
    # Inverted combined date is never guessed; warning emitted.
    assert parsed.items[2].manufacturing_date is None and parsed.items[2].expiry_date is None
    assert any("Mfg/Exp" in w for w in parsed.items[2].warnings)
    # Single number in Qty+Free sets paid_quantity without inventing bonus_quantity.
    assert parsed.items[2].paid_quantity == "3" and parsed.items[2].bonus_quantity is None

    # Slash-separated Qty/Free heading also splits cleanly.
    g2 = TableGridResponse.model_validate(_grid(
        ["Item", "Batch", "Expiry", "Qty/Free", "Rate", "Taxable"],
        [["Med C", "B1", "12/28", "8/2", "10", "80"]],
    ))
    k2 = mapper.map_header_titles(g2.table_headers)
    it2 = mapper.convert(g2, k2).items[0]
    assert (it2.paid_quantity, it2.bonus_quantity) == ("8", "2")


def test_math_inference_and_strict_batch_expiry_guards(isolated_env):
    # Unknown discount column verified strictly by qty * rate - col == taxable across 2 rows.
    headers = ["Description", "Batch", "Expiry", "Qty", "Rate", "Col D", "Taxable"]
    rows = [
        ["Med A", "B1", "08/2028", "4", "50.00", "20.00", "180.00"],
        ["Med B", "B2", "09/2029", "2", "100.00", "10.00", "190.00"],
    ]
    g = TableGridResponse.model_validate(_grid(headers, rows, taxable_total="370.00", invoice_total="370.00"))
    lay = mapper.layout_for(g)
    assert lay["keys"][5] == "discount_amount"
    assert lay["unresolved"] == []

    # Never guess batch/expiry from values when headings are unknown; also collect up to 3 samples.
    unk = TableGridResponse.model_validate(_grid(
        ["Description", "Ref Col 1", "Ref Col 2", "Qty", "Rate", "Taxable"],
        [
            ["Med A", "", "08/2028", "2", "50", "100"],
            ["Med B", "AB1234", "09/2029", "3", "50", "150"],
            ["Med C", "CD5678", "10/2029", "1", "50", "50"],
        ],
    ))
    lay_u = mapper.layout_for(unk)
    assert lay_u["unresolved"] == [1, 2]
    assert lay_u["samples"][1] == ["AB1234", "CD5678"]

    # Misleading Batch heading filled with dates OR Expiry heading without dates -> cleared to unsure!
    bad_be = TableGridResponse.model_validate(_grid(
        ["Description", "Batch", "Expiry", "Qty", "Rate", "Taxable"],
        [
            ["Med A", "08/2028", "BATCH1", "2", "50", "100"],
            ["Med B", "09/2029", "BATCH2", "3", "50", "150"],
        ],
    ))
    lay_be = mapper.layout_for(bad_be)
    assert lay_be["unresolved"] == [1, 2]

    # Tied CGST vs SGST amounts (identical rates) -> NEVER guesses which is which!
    tie = TableGridResponse.model_validate(_grid(
        ["Description", "Batch", "Expiry", "Qty", "Rate", "Taxable", "CGST %", "SGST %", "Tax Col A", "Tax Col B"],
        [
            ["Med A", "B1", "08/28", "2", "100", "200", "2.5", "2.5", "5.00", "5.00"],
            ["Med B", "B2", "09/28", "4", "100", "400", "2.5", "2.5", "10.00", "10.00"],
        ],
    ))
    lay_tie = mapper.layout_for(tie)
    assert 8 in lay_tie["unresolved"] and 9 in lay_tie["unresolved"]


def test_admin_approval_saves_layout_even_without_remember_supplier_and_changed_heading_rechecks(client, admin_client):
    headers = ["Description", "Batch", "Expiry", "Qty", "Rate", "Taxable", "Total"]
    rows = [["Med A", "B1", "12/2028", "2", "50.00", "100.00", "100.00"]]

    def scan_bill(inv_no, hdrs, created_by):
        sid, _ = pipeline.create_session_with_photos(files=[(f"{inv_no}.jpg", "image/jpeg", make_jpeg(marker=len(inv_no) + (1 if created_by == "admin" else 20)))], created_by=created_by)
        return pipeline.classify_and_group_session(
            sid,
            ai_client=FakeAIClient(lambda *_: _grid(hdrs, rows, inv_no=inv_no, taxable_total="100.00", invoice_total="100.00")),
            ai_cfg=dict(FAKE_CFG, extraction_mode="grid"),
            read_items=True,
        )["groups"][0]

    # Operator approval must NOT save a shared layout.
    op_grp = scan_bill("OP-1", headers, "tester")
    for iss in client.get(f"/api/groups/{op_grp['id']}").json()["issues"]:
        if not iss["acknowledged"]:
            client.post(f"/api/issues/{iss['id']}/acknowledge")
    assert client.post(f"/api/groups/{op_grp['id']}/approve", json={"remember_supplier": False}).status_code == 200
    assert admin_client.get("/api/layouts").json()["layouts"] == []

    # Admin approval DOES save the layout by supplier GSTIN even with remember_supplier=False.
    adm_grp = scan_bill("ADM-1", headers, "admin")
    for iss in admin_client.get(f"/api/groups/{adm_grp['id']}").json()["issues"]:
        if not iss["acknowledged"]:
            admin_client.post(f"/api/issues/{iss['id']}/acknowledge")
    res = admin_client.post(f"/api/groups/{adm_grp['id']}/approve", json={"remember_supplier": False})
    assert res.status_code == 200
    assert res.json()["learned"]["layouts_saved"] == 1
    assert len(admin_client.get("/api/layouts").json()["layouts"]) == 1

    # Same GSTIN + identical headings -> reuses saved layout (confirmed=True).
    same = TableGridResponse.model_validate(_grid(headers, rows, inv_no="ADM-2", taxable_total="100.00", invoice_total="100.00"))
    assert mapper.layout_for(same)["confirmed"] is True

    # Same GSTIN + one changed heading -> does NOT reuse; checks again!
    changed_headers = list(headers)
    changed_headers[3] = "Weird Custom Column"
    changed = TableGridResponse.model_validate(_grid(changed_headers, rows, inv_no="ADM-3", taxable_total="100.00", invoice_total="100.00"))
    lay_changed = mapper.layout_for(changed)
    assert lay_changed["confirmed"] is False
    assert lay_changed["unresolved"] == [3]

