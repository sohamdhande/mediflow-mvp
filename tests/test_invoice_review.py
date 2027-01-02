"""Regression coverage for sideways invoices with separate sale and discount columns."""
import csv
import io
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from backend import db, pipeline
from backend.ocr.discount_table import reconcile_table
from backend.schemas import SinglePageResponse
from backend.validation import validate_group
from test_client_ocr_v06 import _make_jpeg_bytes, _sample_ocr_payload
from test_macleods_regressions import _macleods_clean_items
from test_pipeline import FAKE_CFG, FakeAIClient, _read_rows, _scan, client, isolated_env, make_jpeg


def _misread_page():
    items = _macleods_clean_items()
    lines = ["PO NO.: 2515", "CHEQUE NO.: 086150"]
    for item, qty, pct, net in zip(
        items, [80, 54, 30, 10, 28, 16, 67], [80, 54, 54, 9, 28, 16, 67],
        ["2053.08", "1323.87", "1245.79", "4928.40", "1236.48", "1372.07", "13395.72"],
    ):
        gross = Decimal(item["billing_rate"]) * Decimal(item["paid_quantity"])
        discount = gross - Decimal(item["net_amount"])
        lines.append(f"{item['material_code']} {item['item_name']} {item['batch_number']} "
                     f"{item['billing_rate']} {item['paid_quantity']} {gross:,.2f} {pct} "
                     f"{discount:,.2f} 2.50% 2.50% 0.00% {item['net_amount']}")
        item.update(paid_quantity=qty, invoice_quantity=qty, discount_percent=pct,
                    net_amount=net, taxable_value=net)
    lines.extend(["TOTAL: 29,674.20 16,278.48 13,395.72",
                  "CGST 2.50 % 13,395.72 334.89", "SGST 2.50 % 13,395.72 334.89"])
    page = SinglePageResponse.model_validate(dict(
        doc_type="invoice_header", page_number=1, total_pages=3, items=items,
        header=dict(order_number="086150", taxable_total="29674.20", invoice_total="334.89",
                    supplier_name="Supplier", invoice_number="A-01", supplier_gstin="27AAACM4100C1Z9",
                    buyer_gstin="27AANFS0213N1ZZ", invoice_date="30/12/2026", buyer_name="Buyer"),
    ))
    return page, lines


def _check(page, count=3):
    return validate_group(
        group={"is_non_invoice": False, "grouping_confidence": .99, "expected_total_pages": count},
        header=page.header.model_dump(),
        pages=[dict(id="photo", role="invoice_page", page_order=1, printed_page_number=1, printed_total_pages=count)],
        batches=[dict(batch_index=1, status="succeeded", page_numbers=[1])],
        items=[dict(it.model_dump(), id=str(i)) for i, it in enumerate(page.items)],
    )


def test_recover_seven_rows_and_keep_the_invoice_incomplete():
    page, lines = _misread_page()
    assert "QTY_IS_DISCOUNT_PERCENT" in {i["code"] for i in _check(page)[1]}
    assert reconcile_table(page, lines)
    assert [(it.paid_quantity, it.net_amount) for it in page.items] == [
        (it["paid_quantity"], it["net_amount"]) for it in _macleods_clean_items()]
    assert all(it.paid_quantity == it.invoice_quantity for it in page.items)
    assert page.header.taxable_total == "13395.72"
    assert page.header.cgst_total == page.header.sgst_total == "334.89"
    assert page.header.invoice_total is None
    assert page.header.order_number == "2515"
    status, issues, missing = _check(page)
    assert (status, missing) == ("review", [2, 3])
    assert [i["code"] for i in issues] == ["MISSING_PAGES"]
    assert "MISSING_PAYABLE" in {i["code"] for i in _check(page, 1)[1]}


def test_missing_pages_can_be_confirmed_approved_and_exported(client):
    group = _read_rows(_scan(1))
    gid = group["id"]
    with db.get_conn(write=True) as conn:
        conn.execute("UPDATE invoice_groups SET expected_total_pages=3 WHERE id=?", (gid,))
        pipeline._validate_in_conn(conn, gid)
    group = db.get_group_detail(gid)
    assert group["missing_pages"] == [2, 3]
    mp_issue = next(i for i in group["issues"] if i["code"] == "MISSING_PAGES")
    assert mp_issue["severity"] == "review"
    assert not mp_issue["requires_correction"]
    assert client.post(f"/api/issues/{mp_issue['id']}/acknowledge").status_code == 200
    for iss in db.get_group_detail(gid)["issues"]:
        if not iss["acknowledged"]:
            assert client.post(f"/api/issues/{iss['id']}/acknowledge").status_code == 200
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 200
    for fmt in ("csv", "xlsx"):
        export = client.post(f"/api/groups/{gid}/export?format={fmt}")
        assert export.status_code == 200
        assert 'filename="PARTIAL_' in export.headers["Content-Disposition"]


@pytest.mark.parametrize("problem", ["footer", "shift", "partial", "conflicting_code", "bonus", "bad_math"])
def test_ambiguous_discount_table_is_never_partially_applied(problem):
    page, lines = _misread_page()
    if problem == "footer":
        lines[-3] = "TOTAL: 29,674.20 16,200.48 13,395.72"
    elif problem == "shift":
        lines[2], lines[3] = lines[3], lines[2]
    elif problem == "partial":
        lines.pop(5)
    elif problem == "conflicting_code":
        page.items[0].material_code = page.items[1].material_code
    elif problem == "bonus":
        page.items[-1].bonus_quantity = "5"
    else:
        lines[2] = lines[2].replace(" 60 ", " 80 ")
    before = page.model_dump()
    assert not reconcile_table(page, lines)
    assert page.model_dump() == before


def test_equal_sale_and_discount_are_valid_when_arithmetic_matches():
    page, lines = _misread_page()
    assert reconcile_table(page, lines)
    item = page.items[0]
    item.paid_quantity = item.invoice_quantity = item.discount_percent = "20"
    item.billing_rate, item.discount_amount = "10", "40"
    item.net_amount = item.taxable_value = "160"
    assert not any(i["code"] in ("QTY_IS_DISCOUNT_PERCENT", "DISCOUNT_ROW_MISMATCH")
                   for i in _check(page)[1])


def test_invalid_row_cannot_be_confirmed_or_exported_with_legacy_approval(client):
    group = _read_rows(_scan(1))
    gid = group["id"]
    result = client.patch(f"/api/items/{group['items'][0]['id']}", json={
        "billing_rate": "10", "paid_quantity": "20", "discount_percent": "20", "net_amount": "10",
    })
    assert result.status_code == 200
    issue = next(i for i in result.json()["issues"] if i["code"] == "QTY_IS_DISCOUNT_PERCENT")
    assert issue["requires_correction"]
    assert client.post(f"/api/issues/{issue['id']}/acknowledge").status_code == 409
    with db.get_conn(write=True) as conn:
        conn.execute("UPDATE validation_issues SET acknowledged=1 WHERE group_id=?", (gid,))
        conn.execute("UPDATE invoice_groups SET status='approved' WHERE id=?", (gid,))
    assert client.post(f"/api/groups/{gid}/export?format=csv").status_code == 409
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 409
    assert db.get_group_detail(gid)["status"] == "error"


def test_device_ocr_must_match_the_actual_rotated_copy(client, monkeypatch):
    monkeypatch.setattr("backend.preprocess.reading_rotation", lambda _: (90, "Rotated 90°"))
    sid, _ = pipeline.create_session_with_photos(
        files=[("scan.jpg", "image/jpeg", _make_jpeg_bytes(size=(600, 400)))], created_by="tester")
    photo = db.get_session_detail(sid)["photos"][0]
    digest = sha256(Path(photo["enhanced_path"]).read_bytes()).hexdigest()
    payload = _sample_ocr_payload(digest)
    endpoint = f"/api/sessions/{sid}/ocr-results"
    assert client.post(endpoint, json=payload).status_code == 409
    payload["results"][0]["variant"] = "enhanced"
    assert client.post(endpoint, json=payload).status_code == 200
    assert pipeline._load_client_ocr_result(photo["id"], 1).image_variant == "enhanced"


def test_taxable_subtotal_cannot_replace_the_payable():
    page, lines = _misread_page()
    assert reconcile_table(page, lines)
    page.header.invoice_total = page.header.taxable_total
    assert "INVOICE_TOTAL_MISMATCH" in {i["code"] for i in _check(page, 1)[1]}


def test_complete_scan_uses_final_summary_and_exports_the_right_columns(client, monkeypatch):
    # Synthetic extra pages exercise the complete flow without inventing a
    # payable amount for the incomplete source invoice.
    page, lines = _misread_page()
    assert reconcile_table(page, lines)
    page.header.invoice_total = "13395.72"
    header = dict(supplier_name="Supplier", supplier_gstin="27AAACM4100C1Z9", invoice_number="A-01")
    extra = dict(_macleods_clean_items()[0], item_name="Extra", material_code="FG000100",
                 row_number=8, batch_number="SECOND", paid_quantity="1", billing_rate="100",
                 ptr="111.11", taxable_value="100", net_amount="100")
    pages = [
        page.model_dump(),
        dict(doc_type="continuation", page_number=2, total_pages=3, header=header, items=[extra]),
        dict(doc_type="totals", page_number=3, total_pages=3, items=[],
             header=dict(header, taxable_total="13495.72", cgst_total="337.39", sgst_total="337.39",
                         invoice_total="14170.50")),
    ]
    monkeypatch.setattr(pipeline, "ordered_jobs", lambda fn, jobs: [fn(j) for j in jobs])
    sid, _ = pipeline.create_session_with_photos(
        files=[(f"{i}.jpg", "image/jpeg", make_jpeg(marker=i)) for i in range(1, 4)], created_by="tester")
    fake = FakeAIClient(lambda call, _: pages[call - 1])
    group, = pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=FAKE_CFG, read_items=True)["groups"]
    assert group["header"]["invoice_total"] == "14170.50"
    assert group["issues"] == []
    api = f"/api/groups/{group['id']}"
    assert client.post(api + "/approve", json={}).status_code == 200
    response = client.post(api + "/export?format=csv")
    assert response.status_code == 200
    assert "MediFlow.csv" in response.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert len(rows) == 8
    assert [r["Qty"] for r in rows[:7]] == ["60", "50", "30", "10", "25", "50", "20"]
    assert [r["Disc %"] for r in rows[:7]] == ["80", "54", "54", "9", "28", "16", "67"]
    assert [r["Net Amount"] for r in rows[:7]] == [it["net_amount"] for it in _macleods_clean_items()]
    assert all(r["Total Invoice amount"] == "14170.50" for r in rows)


def test_grouped_extraction_checks_only_rows_on_the_right_page(monkeypatch):
    from backend.ocr.tesseract_engine import TesseractOcrEngine

    page, lines = _misread_page()
    raw = page.model_dump()
    raw["header"]["taxable_total"] = "13495.72"
    raw["items"].append(dict(item_name="Extra", source_page=2, net_amount="100.00", paid_quantity="1"))
    monkeypatch.setenv("OCR_ENGINE", "tesseract")
    monkeypatch.setattr("backend.preprocess.reading_rotation", lambda _: (0, None))
    monkeypatch.setattr(TesseractOcrEngine, "available", lambda _: True)
    tokens = [f"5\t1\t1\t1\t{i}\t1\t0\t0\t0\t0\t95\t{text}" for i, text in enumerate(lines)]
    monkeypatch.setattr(TesseractOcrEngine, "_run_tsv", lambda *a, **kw: tokens)
    sid, _ = pipeline.create_session_with_photos(
        files=[("p1.jpg", "image/jpeg", _make_jpeg_bytes(size=(900, 600))),
               ("p2.jpg", "image/jpeg", make_jpeg(marker=2))], created_by="tester")
    photos = db.get_session_detail(sid)["photos"]
    job = dict(pages=list(enumerate(photos, 1)), context="", group_id="group", id="batch")
    parsed, meta = pipeline._extract_batch(job, FakeAIClient(lambda *_: raw), FAKE_CFG)
    assert meta["checked_photos"] == [photos[0]["id"]]
    assert parsed.header.taxable_total == "13495.72"
    assert parsed.items[0].paid_quantity == "60"
    assert parsed.items[-1].net_amount == "100.00"
    assert str(meta["raw_json"]["items"][0]["paid_quantity"]) == "80"
