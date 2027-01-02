"""Synthetic fixtures intentionally use no real scans, customer names or QR payloads."""
import base64
import json

import pytest
from pydantic import ValidationError

from backend import column_mapper as mapper, db, pipeline
from backend.einvoice_qr import discrepancies, parse_payload
from backend.row_reread import supported_change
from backend.schemas import TableGridResponse
from benchmark_golden import grade
from test_pipeline import FAKE_CFG, FakeAIClient, admin_client, client, isolated_env, make_jpeg


def sample():
    return dict(doc_type="invoice_header", page_number="1/1", header=dict(
        supplier_name="Sample", supplier_gstin="27AAACZ1513C1ZT", invoice_number="A/01",
        invoice_date="01/01/2026", invoice_total="108", taxable_total="108"),
        table_headers=["Description", "Batch", "Expiry", "HSN", "Qty", "MRP", "PTR", "Rate/PTS",
                       "Total", "Discount", "Taxable Value"],
        rows=[["Sample A", "L012", "06.2028", "30041090", "2", "90", "70", "60", "120", "12", "108"]])


def scan(grid, created_by="admin"):
    sid, _ = pipeline.create_session_with_photos(files=[("page.jpg", "image/jpeg", make_jpeg())], created_by=created_by)
    result = pipeline.classify_and_group_session(sid, ai_client=FakeAIClient(lambda *_: grid),
                                                ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True)
    return result["groups"][0]


def test_grid_roundtrip_preserves_blanks_and_column_positions():
    raw = sample()
    raw["table_headers"].extend(["Trade Disc.%", "Free Qty"])
    raw["rows"][0].extend([None, "0"])
    order = [2, 1, 0, 5, 4, 3, 6, 7, 8, 9, 10, 11, 12]
    raw["table_headers"] = [raw["table_headers"][i] for i in order]
    raw["rows"][0] = [raw["rows"][0][i] for i in order]
    g = scan(raw)
    row, = g["items"]
    assert (row["item_name"], row["paid_quantity"], row["bonus_quantity"]) == ("Sample A", "2", "0")
    assert row["billing_rate"] == row["pts"] == "60"
    assert row["taxable_value"] == row["net_amount"] == "108"
    assert row["discount_percent"] is None and row["discount_amount"] == "12"
    raw["rows"][0].pop()
    with pytest.raises(ValidationError):
        TableGridResponse.model_validate(raw)


def test_layout_confirmation_reuses_exact_order_and_blocks_new_headings(admin_client):
    raw = sample()
    raw["table_headers"][4] = "Custom Units"
    g = scan(raw)
    page = g["pages"][0]
    layout = page["identity"]["layout"]
    assert layout["unresolved"] == [4]
    issue = next(i for i in g["issues"] if i["code"] == "UNMAPPED_COLUMNS")
    assert admin_client.post(f"/api/issues/{issue['id']}/acknowledge").status_code == 409
    path = f"/api/groups/{g['id']}/layouts/{page['id']}"
    keys = list(layout["keys"])
    keys[4] = "item_name"
    request = dict(fingerprint=layout["fingerprint"], keys=keys, remember=True, updated_at=g["updated_at"])
    assert admin_client.put(path, json=request).status_code == 422
    keys[4] = "invoice_quantity"
    res = admin_client.put(path, json=request)
    assert res.status_code == 200, res.text
    assert res.json()["items"][0]["paid_quantity"] == "2"
    assert not any(i["code"] == "UNMAPPED_COLUMNS" for i in res.json()["issues"])
    assert admin_client.put(path, json=request).status_code == 409
    grid = TableGridResponse.model_validate(raw)
    assert mapper.layout_for(grid)["confirmed"]
    grid.table_headers.reverse()
    assert not mapper.layout_for(grid)["confirmed"]
    grid.table_headers.reverse()
    grid.header.supplier_gstin = "27AAACL1069K1ZF"
    assert not mapper.layout_for(grid)["confirmed"]


def test_map_cannot_overwrite_manual_changes(client):
    g = scan(sample(), created_by="tester")
    item, = g["items"]
    p, = g["pages"]
    layout = p["identity"]["layout"]
    client.patch(f"/api/items/{item['id']}", json={"batch_number": "KEEP"}).raise_for_status()
    updated = db.get_group_detail(g["id"])
    keys = layout["keys"]
    keys[5] = "ignore"
    response = client.put(f"/api/groups/{g['id']}/layouts/{p['id']}",
                          json=dict(fingerprint=layout["fingerprint"], keys=keys, updated_at=updated["updated_at"]))
    assert response.status_code == 409
    assert db.get_group_detail(g["id"])["items"][0]["batch_number"] == "KEEP"


def test_tax_summary_and_duplicate_labels():
    raw = sample()
    raw.update(table_headers=["Taxable Amt", "CGST Rate", "CGST Amt", "SGST Rate", "SGST Amt"],
               rows=[["100", "2.50", "2.50", "2.50", "2.50"]], printed_row_count=1)
    grid = TableGridResponse.model_validate(raw)
    page = mapper.convert(grid, mapper.map_header_titles(grid.table_headers))
    assert page.items == [] and page.doc_type == "totals" and page.printed_row_count == 0
    assert mapper.ambiguous(mapper.map_header_titles(["Qty", "Qty", "Unknown"])) == [0, 1, 2]
    assert mapper.fingerprint(["Disc %"]) != mapper.fingerprint(["Disc"])


def test_qr_is_corroboration_only_and_deduplicates_repeated_pages():
    claims = dict(SellerGstin="27AAACL1069K1ZF", DocNo="X/1", DocDt="29/12/2026",
                  Irn="a"*64, ItemCnt=2, TotInvVal="100.00")
    body = base64.urlsafe_b64encode(json.dumps(dict(data=json.dumps(claims))).encode()).rstrip(b"=")
    qr = parse_payload(b"e30." + body + b".abc")
    assert qr and qr["signature_verified"] is False
    pages = [dict(role="invoice_page", identity=dict(einvoice_qr=qr))] * 2
    header = dict(invoice_number="X/1", invoice_date="29.12.2026", invoice_total="100.02", round_off="-0.02")
    assert list(discrepancies(header, pages, [{}, {}], True)) == []
    header.update(invoice_number="X1", invoice_total="110.00")
    assert [k for k, _ in discrepancies(header, pages, [], True)] == ["invoice_number", "invoice_total", None]
    assert [k for k, _ in discrepancies(header, pages, [], False)] == ["invoice_number"]
    for bad in (b"not-a-code", b"a.____.b", b"a.e30.c", b"https://test.invalid/"):
        assert parse_payload(bad) is None


def test_reread_cannot_change_strength_qty_or_batch():
    assert supported_change("item_name", "Leaft 20 ml", "Leaf 20 ml", "Leaf")
    assert not supported_change("item_name", "Leaft 20 ml", "Leaf 200 ml", "Leaf")
    assert not supported_change("batch_number", "B10", "B1O", "B1O")
    assert not supported_change("paid_quantity", "1", "2", "2")
    assert not supported_change("ptr", "5", "50", "51")


def test_benchmark_reports_silent_error_and_partial_pages():
    ref = [dict(header=dict(invoice_number="1"), items=[{"ptr":"50.00"}])]
    group = dict(header=dict(invoice_number="1"), missing_pages=[2], issues=[], items=[dict(id="row", ptr="5")])
    stats = grade(ref, dict(groups=[group]))
    assert stats["silent"] == ["invoice-1.row-1.ptr"] and stats["structural"] == ["invoice-1.pages"]
    group["issues"].append(dict(field="ptr", item_id="row"))
    assert not grade(ref, dict(groups=[group]))["silent"]


def test_free_units_do_not_change_billed_units_or_invent_a_total():
    raw = sample()
    raw["table_headers"][4] = "Qty Billed"
    raw["table_headers"].append("Free")
    raw["rows"][0].append("1")
    grid = TableGridResponse.model_validate(raw)
    row, = mapper.convert(grid, mapper.map_header_titles(grid.table_headers)).items
    assert (row.paid_quantity, row.bonus_quantity, row.invoice_quantity) == ("2", "1", None)
    grid.rows[0] = [None] * len(grid.table_headers)
    grid.rows[0][-2] = "108"
    assert len(mapper.convert(grid, mapper.map_header_titles(grid.table_headers)).items) == 1


def test_reread_rejects_unrelated_name_and_embedded_strength():
    assert supported_change("item_name", "Smaple 20", "Sample 20", "Sample")
    assert not supported_change("item_name", "Sample10", "Sample20", "Sample20")
    assert not supported_change("item_name", "Brand", "Other", "Other")
    assert not supported_change("item_name", "Sample", "Samples", " ")


def test_reread_tracks_source_and_only_applies_corroborated_spelling(client):
    from backend import row_reread
    raw = sample()
    raw["rows"][0][0] = "Sampl A"
    g = scan(raw, created_by="tester")
    item, = g["items"]
    iid, gid = item["id"], g["id"]
    evidence = dict(band=[.3, .4], photo=g["pages"][0]["id"], original=False, disputes={"item_name": "Sample"})
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT OR REPLACE INTO ocr_runs VALUES(?,?)",
                     (gid, db.json_dumps(dict(row_evidence={iid: evidence}))))
        conn.execute("UPDATE invoice_groups SET status='review' WHERE id=?", (gid,))
        conn.execute("""INSERT INTO validation_issues
            (id,group_id,item_id,code,severity,category,field,message,created_at)
            VALUES(?,?,?,'OCR_ROW_CONFLICT','review','medicine','item_name','Check printed name',?)""",
                     (db.new_id("iss"), gid, iid, db.utc_now()))
    assert client.get(f"/api/items/{iid}/source").headers["content-type"] == "image/jpeg"
    fake = FakeAIClient(lambda *_: dict(item_name="Sample A", batch_number="L012", paid_quantity="8"))
    row_reread.check_rows(gid, fake, dict(FAKE_CFG, row_rereads=3))
    result = db.get_group_detail(gid)
    assert result["items"][0]["item_name"] == "Sample A"
    assert result["items"][0]["paid_quantity"] == "2"
    assert result["row_checks"][iid]["applied"] == {"item_name": "Sampl A"}


def test_layout_does_not_silently_ignore_newly_populated_columns(admin_client):
    raw = sample()
    raw["table_headers"].append("Other rate")
    raw["rows"][0].append(None)
    g = scan(raw)
    page, = g["pages"]
    layout = page["identity"]["layout"]
    assert layout["keys"][-1] == "ignore"
    admin_client.put(f"/api/groups/{g['id']}/layouts/{page['id']}",
                     json=dict(fingerprint=layout["fingerprint"], keys=layout["keys"],
                               remember=True, updated_at=g["updated_at"])).raise_for_status()
    raw["rows"][0][-1] = "99"
    assert mapper.layout_for(TableGridResponse.model_validate(raw))["unresolved"] == [11]


def test_inverted_medicine_dates_block_approval_and_legacy_escalation(client):
    raw = sample()
    raw["table_headers"].append("Mfg Date")
    raw["rows"][0].append("10/2029")
    g = scan(raw)
    issue = next(i for i in g["issues"] if i["code"] == "EXPIRY_BEFORE_MANUFACTURE")
    assert issue["requires_correction"]
    fake = FakeAIClient(lambda *_: {})
    pipeline._compare_escalation(g["id"], g["batches"][0]["id"], fake, FAKE_CFG)
    assert fake.calls == 0


def test_mixed_column_orders_and_aliases_preserve_the_same_product():
    """Exercise mapping independently of provider variability or supplier identity."""
    import random
    rng = random.Random(2027)
    columns = [
        (["Description", "Product Name", "Item"], "Sample 100 MG", "item_name"),
        (["Batch No.", "Lot No", "B.No."], "0001A", "batch_number"),
        (["Expiry", "Exp. Dt.", "Use Before"], "08/28", "expiry_date"),
        (["HSN Code", "HSN"], "30041090", "hsn_code"),
        (["Billed Qty", "Sale Qty", "Qty"], "20", "paid_quantity"),
        (["Disc.%", "Discount Rate"], "80", "discount_percent"),
        (["Discount Amt", "Disc Rs"], "1600.00", "discount_amount"),
        (["Price S.P.", "Unit Rate"], "100.00", "billing_rate"),
        (["PTR", "Price T.P."], "115.00", "ptr"),
        (["MRP Incl.", "Rev MRP"], "145.50", "mrp"),
        (["Free", "Bonus Qty"], None, "bonus_quantity"),
        (["Taxable Amount", "Assessable Value"], "400.00", "taxable_value"),
        (["Net Amt", "Net Value"], "420.00", "net_amount"),
        (["CGST Rate%", "CGST %"], "2.50", "cgst_rate"),
        (["CGST Amount", "CGST Amt"], "10.00", "cgst_amount"),
    ]
    for _ in range(100):
        rng.shuffle(columns)
        raw = sample()
        raw.update(table_headers=[rng.choice(c[0]) for c in columns], rows=[[c[1] for c in columns]])
        grid = TableGridResponse.model_validate(raw)
        keys = mapper.map_header_titles(grid.table_headers)
        assert not mapper.ambiguous(keys)
        row, = mapper.convert(grid, keys).items
        for _, value, field in columns:
            assert getattr(row, field) == value


def _section_page(rows):
    raw = sample()
    raw.update(table_headers=["Description", "Batch", "Qty", "Amount", "Taxable Value",
                              "CGST Amount", "SGST Amount", "Total"], rows=rows, printed_row_count=len(rows))
    grid = TableGridResponse.model_validate(raw)
    keys = mapper.map_header_titles(grid.table_headers)
    return mapper.convert(grid, keys), grid, keys


@pytest.mark.parametrize("change", ["none", "quantity", "name", "tax", "insufficient"])
def test_cross_page_subtotal_requires_independent_exact_sums(change):
    first, *_ = _section_page([["A", "AA11", "2", "100", "100", "2.50", "2.50", "105"]])
    previous = [first.items[0].model_dump()] if change != "insufficient" else []
    summary = [None, None, "5", "250", None, "6.25", "6.25", "262.50"]
    if change == "quantity":
        summary[2] = "6"
    if change == "tax":
        summary[5] = "6.26"
    if change == "name":
        summary[0] = "Product C"
    page, grid, keys = _section_page([["B", "BB22", "3", "150", "150", "3.75", "3.75", "157.50"], summary])
    removed = mapper.exclude_section_totals(page, grid, keys, previous)
    assert removed == ([1] if change == "none" else [])
    assert page.printed_row_count == len(page.items) == 2 - len(removed)
    assert len(grid.rows) == 2


def test_dual_net_headings_need_consistent_tax_and_quantity_evidence():
    raw = sample()
    raw.update(table_headers=["Description", "Qty", "Net Amount", "Taxable Value", "IGST Amt", "Total"],
               rows=[["A", "4", "30", "120", "6", "126"], ["B", "2", "10", "20", "1", "21"]])
    grid = TableGridResponse.model_validate(raw)
    mapped = mapper.layout_for(grid)
    assert mapped["keys"][2] == "ignore" and mapped["keys"][-1] == "net_amount"
    assert mapper.convert(grid, mapped["keys"]).items[0].net_amount == "126"
    grid.rows[1][-1] = "20"
    assert mapper.layout_for(grid)["unresolved"] == [2, 5]


def test_merged_dates_and_discount_need_matching_columns_and_exact_math():
    raw = sample()
    raw.update(table_headers=["Product", "Mfg Dt", "Exp Dt", "Qty", "Sale Rate", "Amount",
                              "Disc Amt", "Net Rate", "Taxable Amount", "Total"],
               rows=[["A", None, "02-25 03-27", "4", "15", "60", "15", "15", "60", "63"],
                     ["B", None, "02-28 03-27", "4", "15", "60", "15", "15", "45", "47.25"]])
    grid = TableGridResponse.model_validate(raw)
    a, b = mapper.convert(grid, mapper.map_header_titles(grid.table_headers)).items
    assert (a.manufacturing_date, a.expiry_date, a.discount_amount) == ("02-25", "03-27", None)
    assert (b.manufacturing_date, b.expiry_date, b.discount_amount) == (None, "02-28 03-27", "15")


def test_padding_only_equivalence_requires_matching_seller_and_irn():
    qr = dict(invoice_number="3/AB/90", supplier_gstin="27AAACL1069K1ZF", irn="a"*64)
    pages = [dict(role="invoice_page", identity=dict(einvoice_qr=qr))]
    header = dict(qr, invoice_number="003/AB/90")
    assert list(discrepancies(header, pages, [], True)) == []
    assert header["invoice_number"] == "003/AB/90"
    for changes in (dict(irn=None), dict(invoice_number="003-AB/90"), dict(supplier_gstin=None)):
        assert next(discrepancies(dict(header, **changes), pages, [], True))[0] == "invoice_number"


def test_packing_slip_is_separate_from_po_and_dosage_is_preserved():
    from backend.ocr.field_extractor import reconcile_page_header, extract_labeled_fields
    from backend.ocr.base import OcrLine, OcrPageResult
    line = OcrLine("P.Slip No. 0012 [01-02-26]", [0,0,200,20], [0,0,200,20], .99)
    result = OcrPageResult(engine="paddleocr-js", page_number=1, width=200, height=100,
                           orig_width=200, orig_height=100, full_text=line.text, lines=[line])
    fields = extract_labeled_fields(result)
    header = TableGridResponse.model_validate(sample()).header
    header.order_number = "0012 [01-02-26]"
    assert reconcile_page_header(header, fields) and header.order_number is None
    header.order_number = "0012"
    fields["order_number"] = dict(value="0012", confidence=.99)
    assert not reconcile_page_header(header, fields) and header.order_number == "0012"
    assert pipeline._ocr_equal("item_name", "Medicine - 10 mg", "MEDICINE-10 mg")
    assert not pipeline._ocr_equal("item_name", "Medicine 10 mg", "Medicine 20 mg")
    assert not pipeline._ocr_equal("item_name", "Medicine 10 mg", "Medicine mg")


def test_rate_correction_requires_a_complete_invoice_and_footer():
    from backend.ocr.table_extractor import reconcile_invoice_quantity
    grid = TableGridResponse.model_validate(sample())
    p = mapper.convert(grid, mapper.map_header_titles(grid.table_headers))
    meta = {"rate_candidates": [dict(index=0, quantity="3", rate="40")]}
    identity = dict(printed_quantity="4")
    reconcile_invoice_quantity([(p, identity, meta)])
    assert p.items[0].paid_quantity == "2"
    identity["printed_quantity"] = "3"
    p.total_pages = 2
    reconcile_invoice_quantity([(p, identity, meta)])
    assert p.items[0].paid_quantity == "2"
    p.total_pages = 1
    reconcile_invoice_quantity([(p, identity, meta)])
    assert identity["quantity_repair"]["old_qty"] == "2"
    assert p.items[0].paid_quantity == "3" and p.items[0].billing_rate == "40"


def test_manual_correction_updates_ocr_review_for_that_field_only(client):
    g = scan(sample(), created_by="tester")
    iid, gid = g["items"][0]["id"], g["id"]
    evidence = dict(photo=g["pages"][0]["id"], disputes={"item_name": "Sample B", "batch_number": "B002"})
    with db.get_conn(write=True) as conn:
        conn.execute("INSERT OR REPLACE INTO ocr_runs VALUES(?,?)",
                     (gid, db.json_dumps(dict(row_evidence={iid: evidence}))))
        for field in evidence["disputes"]:
            conn.execute("""INSERT INTO validation_issues
                (id,group_id,item_id,code,severity,category,field,message,created_at)
                VALUES(?,?,?,'OCR_ROW_CONFLICT','review','medicine',?,'Original message',?)""",
                         (db.new_id("iss"), gid, iid, field, db.utc_now()))
    url = f"/api/items/{iid}"
    first = client.patch(url, json=dict(item_name="Sample C")).json()
    assert any("Sample C" in i["message"] for i in first["issues"])
    second = client.patch(url, json=dict(item_name="Sample B")).json()
    assert [i["field"] for i in second["issues"] if i["code"] == "OCR_ROW_CONFLICT"] == ["batch_number"]


def test_small_qr_retry_never_uses_invalid_payloads():
    from types import SimpleNamespace as Obj
    from PIL import Image
    from backend.einvoice_qr import _read_codes
    code = Obj(position=Obj(top_left=Obj(x=10,y=10), top_right=Obj(x=110,y=10),
                            bottom_left=Obj(x=10,y=110), bottom_right=Obj(x=110,y=110)),
               valid=False, bytes=b"invalid")
    def read(image, **kwargs):
        if kwargs.get("return_errors"):
            return [code]
        assert image.size == (248,248)
        return [Obj(valid=True, bytes=b"recovered")]
    reader = Obj(BarcodeFormat=Obj(QRCode=1), read_barcodes=read)
    assert list(_read_codes(Image.new("L",(130,130)),reader)) == [b"recovered"]


def test_explicit_tax_inclusive_cell_requires_exact_amount_and_batch():
    from types import SimpleNamespace as Obj
    from backend.ocr.table_extractor import _printed_tax_inclusive_value
    product = Obj(batch_number="B987", expiry_date="02/28", taxable_value="200", net_amount="200",
                  cgst_amount="5", sgst_amount="5", igst_amount=None)
    row = Obj(batch_number_raw="B987", expiry_date_raw="02/28", bbox=[10,180,400,205])
    cell = Obj(text="210", bbox=[880,190,950,212], confidence=.99)
    data = Obj(width=1000, lines=[Obj(text="Total Value", bbox=[860,50,970,80], confidence=.98), cell])
    assert _printed_tax_inclusive_value(data,row,product) == "210"
    product.batch_number = "B988"
    assert _printed_tax_inclusive_value(data,row,product) is None
    product.batch_number = "B987"
    cell.text = "210.50"
    assert _printed_tax_inclusive_value(data,row,product) is None


def test_saved_layouts_crud_and_validation(admin_client):
    from backend import column_mapper

    titles = ["Product", "Batch", "Custom Extra"]
    fp = column_mapper.fingerprint(titles)
    gstin = "27AACCH1407M1ZN"
    with db.get_conn(write=True) as conn:
        conn.execute(
            "INSERT INTO invoice_layouts (gstin, fingerprint, titles, mapping, confirmed_by, updated_at) VALUES (?, ?, ?, ?, 'op', ?)",
            (gstin, fp, db.json_dumps(titles), db.json_dumps(["item_name", "batch_number", "ignore"]), db.utc_now()),
        )
    listed = admin_client.get("/api/layouts")
    assert listed.status_code == 200
    body = listed.json()
    assert len(body["layouts"]) == 1
    assert body["layouts"][0]["gstin"] == gstin
    assert "item_name" in body["choices"]

    # Reject duplicate mapping or bad fingerprint
    bad_dup = admin_client.put(f"/api/layouts/{gstin}/{fp}", json={"keys": ["item_name", "item_name", "ignore"]})
    assert bad_dup.status_code == 422
    bad_fp = admin_client.put(f"/api/layouts/{gstin}/not-a-hash", json={"keys": ["item_name", "batch_number", "ignore"]})
    assert bad_fp.status_code == 400

    # Valid update persists
    upd = admin_client.put(f"/api/layouts/{gstin}/{fp}", json={"keys": ["item_name", "batch_number", "pack"]})
    assert upd.status_code == 200
    assert upd.json()["keys"] == ["item_name", "batch_number", "pack"]

    # Delete removes row
    assert admin_client.delete(f"/api/layouts/{gstin}/{fp}").status_code == 200
    assert admin_client.get("/api/layouts").json()["layouts"] == []


def test_template_format_options_and_default_grid_mode(admin_client, monkeypatch):
    from backend import csv_engine

    monkeypatch.delenv("EXTRACTION_MODE", raising=False)
    health = admin_client.get("/api/health").json()
    assert health["extraction_mode"] == "grid"
    assert health["single_pass"] is True

    tpl = admin_client.get("/api/templates").json()["templates"][0]
    assert tpl["format_options"]["derive_line_taxes"] is True
    assert tpl["format_options"]["decimal_mode"] == "preserve"
    assert tpl["format_options"]["disc_percent_mode"] == "preserve"

    bad = admin_client.put(f"/api/templates/{tpl['id']}", json={"mapping": tpl["mapping"], "format_options": {"decimal_mode": "bogus"}})
    assert bad.status_code == 422

    saved = admin_client.put(
        f"/api/templates/{tpl['id']}",
        json={
            "name": tpl["name"],
            "mapping": tpl["mapping"],
            "date_format": "DD/MM/YYYY",
            "encoding": "utf-8-sig",
            "format_options": {"derive_line_taxes": False, "disc_percent_mode": "integer", "decimal_mode": "fixed_2"},
        },
    ).json()
    assert saved["format_options"] == {"derive_line_taxes": False, "disc_percent_mode": "integer", "decimal_mode": "fixed_2"}

    headers, rows = csv_engine.build_rows_for_template(
        template=saved,
        header={
            "invoice_number": "004/26/S/7300",
            "invoice_date": "29-12-2026",
            "taxable_total": "100.00",
            "cgst_total": "2.50",
            "sgst_total": "2.50",
            "invoice_total": "105",
        },
        items=[{
            "row_number": 1, "item_name": "TEST", "batch_number": "00123", "hsn_code": "00300490",
            "discount_percent": "54.00", "billing_rate": "10", "ptr": "12.5", "net_amount": "100",
            "cgst_rate": "2.50%", "sgst_rate": "2.50%",
        }],
    )
    row_map = dict(zip(headers, rows[0]))
    assert row_map["Invoice number"] == "004/26/S/7300"
    assert row_map["Invoice date"] == "29/12/2026"
    assert row_map["Disc %"] == "54"
    assert row_map["Billing_Rate"] == "10.00"
    assert row_map["PTR"] == "12.50"
    assert row_map["CGST_Amt"] == ""
    assert row_map["SGST_Amt"] == ""
    assert row_map["Total Invoice amount"] == "105.00"
    assert row_map["BatchNo"] == "00123"
    assert row_map["HSN_Code"] == "00300490"

    # Strip zeros + fixed_2 discount %
    saved["format_options"] = {"derive_line_taxes": True, "disc_percent_mode": "fixed_2", "decimal_mode": "strip_zeros"}
    headers2, rows2 = csv_engine.build_rows_for_template(
        template=saved,
        header={"invoice_number": "004/26/S/7300", "taxable_total": "100.00", "cgst_total": "2.50", "sgst_total": "2.50"},
        items=[{"row_number": 1, "item_name": "TEST", "discount_percent": "54", "billing_rate": "10.00", "net_amount": "100.00", "cgst_rate": "2.50", "sgst_rate": "2.50"}],
    )
    row_map2 = dict(zip(headers2, rows2[0]))
    assert row_map2["Disc %"] == "54.00"
    assert row_map2["Billing_Rate"] == "10"
    assert row_map2["CGST_Amt"] == "2.5"


def test_five_page_optimizations_headers_totals_orientation_and_priority(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from backend import orientation, row_reread, schemas

    # 1. Preferred angle is tried first (fast early exit on sideways 5-page stacks).
    tried = []
    monkeypatch.setattr(orientation.shutil, "which", lambda _name: "/usr/bin/tesseract")
    def fake_score(img, _binary):
        # Record angle by aspect ratio/size isn't enough; use call order check via count.
        tried.append(img.size)
        return (120, 12) if len(tried) == 1 else (10, 1)
    monkeypatch.setattr(orientation, "_score", fake_score)
    angle, _ = orientation.reading_rotation(Image.new("RGB", (800, 1200)), preferred_angle=90)
    assert angle == 90 and len(tried) == 1

    # 2. Full-res rotated original crop is preferred over downscaled enhanced JPEG.
    orig_path = tmp_path / "orig.jpg"
    enh_path = tmp_path / "enh.jpg"
    Image.new("RGB", (2400, 3200), (255, 255, 255)).save(orig_path, "JPEG")
    Image.new("RGB", (1600, 1200), (255, 255, 255)).save(enh_path, "JPEG")
    cropped = row_reread.crop_bytes(
        {"original_path": str(orig_path), "enhanced_path": str(enh_path), "preprocess_notes": ["Rotated 90° counterclockwise"]},
        {"original": False, "band": [0.4, 0.5]},
    )
    with Image.open(io.BytesIO(cropped)) as cim:
        assert cim.size == (3200, 241)

    # 3. Priority puts page-4 error & HSN issues ahead of page-1 item_name warnings.
    items = [
        {"id": "i1", "source_page": 1, "item_order": 1},
        {"id": "i2", "source_page": 4, "item_order": 1},
        {"id": "i3", "source_page": 4, "item_order": 2},
    ]
    issues = {
        "i1": [{"severity": "review", "field": "item_name"}],
        "i2": [{"severity": "review", "field": "hsn_code"}],
        "i3": [{"severity": "error", "field": "net_amount"}],
    }
    ordered = sorted(items, key=lambda it: row_reread._priority_key(it, issues))
    assert [it["id"] for it in ordered] == ["i3", "i2", "i1"]

    # 4. 5-page grid scan reads each page independently without sharing page-1 headers or lowering effort.
    headers = ["Product Name", "Batch", "Qty", "Billing Rate", "Taxable", "Total"]
    seen_calls = []

    def fake_completion(_client, cfg, *, system_prompt, user_content, schema_cls, stage_label, **_kw):
        idx = int(stage_label.split()[-1])
        seen_calls.append((idx, cfg.get("effort_override"), user_content[0]["text"]))
        is_last = idx == 5
        hdr = {
            "supplier_name": "FivePage Pharma",
            "supplier_gstin": "27AAACM4100C1Z9",
            "invoice_number": "INV/5P/01",
            "invoice_date": "02-01-2027",
            "taxable_total": "500.00" if is_last else "100.00",
            "invoice_total": "525.00" if is_last else "105.00",
        }
        payload = {
            "doc_type": "totals" if is_last else ("invoice_header" if idx == 1 else "continuation"),
            "page_number": None if is_last else idx,
            "total_pages": None if is_last else 5,
            "header": hdr,
            "table_headers": headers,
            "rows": [[f"Med {idx}", f"B00{idx}", "1", "100.00", "100.00", "105.00"]],
            "printed_row_count": 1,
        }
        return schemas.TableGridResponse.model_validate(payload), {
            "provider": "gemini", "model": "test", "attempt_count": 1, "prompt_tokens": 10, "completion_tokens": 10, "raw_json": payload,
        }

    monkeypatch.setattr(pipeline, "call_json_completion", fake_completion)
    monkeypatch.setattr("backend.einvoice_qr.decode_einvoice_qr", lambda *_a, **_kw: None)
    monkeypatch.setattr(pipeline, "_load_client_ocr_result", lambda *_a, **_kw: None)
    files = [(f"p{i}.jpg", "image/jpeg", make_jpeg(marker=i)) for i in range(1, 6)]
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    detail = pipeline.classify_and_group_session(sid, ai_client=object(), ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True)
    assert len(seen_calls) == 5
    # No page should receive page-1 header_hint or effort_override='low'.
    by_idx = {idx: (eff, txt) for idx, eff, txt in seen_calls}
    for idx in (1, 2, 3, 4, 5):
        assert by_idx[idx][0] is None
        assert "Product Name" not in by_idx[idx][1]
    assert len(detail["groups"]) == 1
    grp = detail["groups"][0]
    assert len(grp["items"]) == 5
    # Faint p.5 page_number=None still replaced p.1 subtotal with full invoice totals!
    assert grp["header"]["taxable_total"] == "500.00"
    assert grp["header"]["invoice_total"] == "525.00"

    # 5. Initial single-page _save_batch flags 1-digit invoice_number mismatch instead of dropping the page.
    with db.get_conn(write=True) as conn:
        batch_id = grp["batches"][3]["id"]
        photo_id = grp["pages"][3]["id"]
        parsed_mismatch = schemas.SinglePageResponse.model_validate({
            "doc_type": "continuation", "page_number": 4, "total_pages": 5,
            "header": {"invoice_number": "INV/5P/09"},
            "items": [{"source_page": 4, "row_number": 4, "item_name": "Med 4", "batch_number": "B004", "paid_quantity": "1", "billing_rate": "100.00", "taxable_value": "100.00", "net_amount": "105.00"}],
        })
        pipeline._save_batch(conn, {"id": batch_id, "group_id": grp["id"], "pages": [(4, {"id": photo_id, "identity_json": "{}"})]}, parsed_mismatch, {"provider": "gemini", "model": "test", "prompt_tokens": 0, "completion_tokens": 0, "raw_json": {}})
    refreshed = db.get_group_detail(grp["id"])
    assert len(refreshed["items"]) == 5
    assert any(i["code"] == "OCR_AI_CONFLICT" and i["field"] == "invoice_number" for i in refreshed["issues"])


def test_row_reread_crop_applies_exif_orientation_on_original(tmp_path):
    import io
    from PIL import Image, ImageDraw
    from backend import row_reread

    # Stored pixels are 400x200 landscape; EXIF Orientation=6 displays upright as 200x400 portrait
    # (90 deg CW). Raw left quarter (x=0..99) becomes the TOP quarter (y=0..99) upright.
    img = Image.new("RGB", (400, 200), (0, 0, 255))
    ImageDraw.Draw(img).rectangle([0, 0, 99, 199], fill=(255, 0, 0))
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW for upright display
    orig_path = tmp_path / "exif_orig.jpg"
    img.save(orig_path, "JPEG", quality=95, exif=exif.tobytes())

    cropped = row_reread.crop_bytes(
        {"original_path": str(orig_path), "enhanced_path": str(orig_path)},
        {"original": True, "band": [0.0, 0.25]},
    )
    with Image.open(io.BytesIO(cropped)) as cim:
        assert cim.size == (200, 101)
        r, _g, b = cim.getpixel((cim.width // 2, cim.height // 2))
        assert r > 200 and b < 60


def test_grid_mode_independent_supplier_layouts_and_failure_isolation(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from backend import schemas
    from backend.ai_client import AIExtractionError

    layout_a = ["Item", "Batch", "Expiry", "Qty", "MRP", "Taxable"]
    layout_b = ["Product Description", "Lot No", "Use Before", "Sale Qty", "PTR", "Net Value"]
    calls = []

    def fake_completion(_client, cfg, *, system_prompt, user_content, schema_cls, stage_label, **_kw):
        idx = int(stage_label.split()[-1])
        calls.append((idx, cfg.get("effort_override"), user_content[0]["text"]))
        if idx == 1:
            payload = {
                "doc_type": "invoice_header", "page_number": 1, "total_pages": 1,
                "header": {"supplier_name": "Alpha Pharma", "supplier_gstin": "27AAACM4100C1Z9", "invoice_number": "A/101"},
                "table_headers": layout_a,
                "rows": [["Alpha Tab", "AB1", "08/2028", "5", "100.00", "400.00"]],
                "printed_row_count": 1,
            }
        else:
            payload = {
                "doc_type": "invoice_header", "page_number": 1, "total_pages": 1,
                "header": {"supplier_name": "Beta Meds", "supplier_gstin": "27AACCH1407M1ZN", "invoice_number": "B/202"},
                "table_headers": layout_b,
                "rows": [["Beta Cap", "BB2", "09/2028", "3", "200.00", "550.00"]],
                "printed_row_count": 1,
            }
        return schemas.TableGridResponse.model_validate(payload), {
            "provider": "gemini", "model": "test", "attempt_count": 1, "prompt_tokens": 10, "completion_tokens": 10, "raw_json": payload,
        }

    monkeypatch.setattr(pipeline, "call_json_completion", fake_completion)
    monkeypatch.setattr("backend.einvoice_qr.decode_einvoice_qr", lambda *_a, **_kw: None)
    monkeypatch.setattr(pipeline, "_load_client_ocr_result", lambda *_a, **_kw: None)

    files = [("sup_a.jpg", "image/jpeg", make_jpeg(marker=11)), ("sup_b.jpg", "image/jpeg", make_jpeg(marker=22))]
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    detail = pipeline.classify_and_group_session(
        sid, ai_client=object(), ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True
    )
    by_idx = {idx: (eff, txt) for idx, eff, txt in calls}
    assert set(by_idx) == {1, 2}
    assert by_idx[1][0] is None and by_idx[2][0] is None
    assert "Item" not in by_idx[2][1] and "Taxable" not in by_idx[2][1]
    assert len(detail["groups"]) == 2
    layouts = {g["header"]["invoice_number"]: g["pages"][0]["identity"]["layout"]["titles"] for g in detail["groups"]}
    assert layouts == {"A/101": layout_a, "B/202": layout_b}

    # Photo 1 failing must not stop photo 2 from running and saving its pending read.
    fail_calls = []
    def fail_first(_client, cfg, *, stage_label, user_content, **kw):
        idx = int(stage_label.split()[-1])
        fail_calls.append(idx)
        if idx == 1:
            raise AIExtractionError("simulated timeout", retryable=True)
        return fake_completion(_client, cfg, stage_label=stage_label, user_content=user_content, **kw)

    monkeypatch.setattr(pipeline, "call_json_completion", fail_first)
    sid2, _ = pipeline.create_session_with_photos(
        files=[("fail_a.jpg", "image/jpeg", make_jpeg(marker=33)), ("ok_b.jpg", "image/jpeg", make_jpeg(marker=44))],
        created_by="tester",
    )
    with pytest.raises(HTTPException) as exc_info:
        pipeline.classify_and_group_session(
            sid2, ai_client=object(), ai_cfg=dict(FAKE_CFG, extraction_mode="grid"), read_items=True
        )
    assert exc_info.value.status_code == 502
    assert sorted(fail_calls) == [1, 2]
    with db.get_conn() as conn:
        saved = conn.execute(
            "SELECT p.upload_order FROM pending_page_reads r JOIN uploaded_photos p ON p.id=r.photo_id WHERE p.session_id=?",
            (sid2,),
        ).fetchall()
    assert [r["upload_order"] for r in saved] == [2]

