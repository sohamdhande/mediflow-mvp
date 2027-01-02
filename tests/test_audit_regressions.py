"""End-to-end audit regressions on synthetic invoices and temporary databases."""
import csv
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

from openpyxl import load_workbook
from fastapi.testclient import TestClient

from test_pipeline import FAKE_CFG, FakeAIClient, _scan, _read_rows, isolated_env, client
from test_client_ocr_v06 import _make_jpeg_bytes, _sample_ocr_payload
from benchmark_ocr import score_extraction
from backend import ai_client, auth, critical_fields, csv_engine, db, pipeline
from backend.app import app
from backend.grouping import group_photos_by_identity
from backend.ocr.base import OcrPageResult, OcrLine
from backend.ocr.table_extractor import extract_table_rows_from_ocr


def _upload():
    jpeg = _make_jpeg_bytes()
    sid, _ = pipeline.create_session_with_photos(files=[("bill.jpg", "image/jpeg", jpeg)], created_by="tester")
    return sid, _sample_ocr_payload(hashlib.sha256(jpeg).hexdigest(), invoice_line="Invoice No.: A/12")


def _classify(sid):
    ai = FakeAIClient(lambda *_: {"pages": [dict(photo_index=1, page_number=1, total_pages=1,
        supplier_name="Test Co", invoice_number="A12", supplier_gstin="27AAACM9401C1ZV", has_medicine_rows=True)]})
    return pipeline.classify_and_group_session(sid, ai_client=ai, ai_cfg=FAKE_CFG)["groups"][0]


def _conflict(client):
    sid, data = _upload()
    assert client.post(f"/api/sessions/{sid}/ocr-results", json=data).json()["saved"] == 1
    group = _read_rows(_classify(sid))
    assert group["ocr_summary"]["bypassed_server_ocr"] == 1
    assert any(i["code"] == "OCR_AI_CONFLICT" for i in group["issues"])
    return group


def _ack(client, group, skip_ocr=False):
    for issue in group["issues"]:
        if skip_ocr and issue["code"].startswith("OCR_"):
            continue
        assert client.post("/api/issues/" + issue["id"] + "/acknowledge").status_code == 200


def test_conflict_blocks_approval_and_confirmation_matches_downloads(client):
    group = _conflict(client)
    root = "/api/groups/" + group["id"]
    issue = next(i for i in group["issues"] if i["code"] == "OCR_AI_CONFLICT")
    assert client.post("/api/issues/" + issue["id"] + "/acknowledge").status_code == 409
    _ack(client, group, skip_ocr=True)
    assert client.post(root + "/approve", json={}).status_code == 409
    row = next(e for e in client.get(root + "/evidence").json()["evidence"] if e["field_name"] == "invoice_number")
    revision = {"If-Match": '"{}:{}"'.format(row["id"], row["updated_at"])}
    confirm = root + "/evidence/invoice_number/confirm"
    assert client.post(confirm, headers=revision).json()["raw_value"] == "A/12"
    assert client.post(confirm, headers=revision).status_code == 409
    assert client.post(root + "/preview-export").json()["rows"][0][0] == "A/12"
    assert client.post(root + "/evidence/verify").json()["ocr_summary"]["conflicts"] == 0
    updated = client.patch(root + "/header", json={"invoice_number": "FIXED/0001"}).json()
    assert updated["header"]["invoice_number_raw"] == "FIXED/0001"
    assert client.post(root + "/preview-export").json()["rows"][0][0] == "FIXED/0001"
    _ack(client, updated)
    assert client.post(root + "/approve", json={}).status_code == 200
    for fmt in ("csv", "import", "xlsx"):
        response = client.post(root + "/export?format=" + fmt)
        assert response.status_code == 200, response.text[:120]
        if fmt == "xlsx":
            assert load_workbook(io.BytesIO(response.content)).active["A2"].value == "FIXED/0001"
        else:
            assert list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))[1][0] == "FIXED/0001"
    archives = db.get_group_detail(group["id"])["exports"]
    assert len(archives) == 3
    for archive in archives:
        assert client.get("/api/exports/" + archive["id"] + "/download").status_code == 200


def test_page_change_replaces_crops_and_confirmation(client):
    group = _conflict(client)
    gid = group["id"]
    def crop():
        with db.get_conn() as conn:
            return conn.execute("SELECT * FROM critical_field_evidence WHERE group_id=? AND field_name='invoice_number'", (gid,)).fetchone()
    old = crop()
    assert Path(old["crop_path"]).exists()
    assert client.post(f"/api/groups/{gid}/evidence/invoice_number/confirm").status_code == 200
    updated = pipeline.reorder_pages(gid, [group["pages"][0]["id"]])
    assert updated["ocr_summary"]["pages_scanned"] == 1
    assert not Path(old["crop_path"]).exists()
    assert crop()["id"] != old["id"] and not crop()["confirmed"]


def test_reject_wrong_geometry_and_ignore_blank_client_text(client):
    sid, payload = _upload()
    url = f"/api/sessions/{sid}/ocr-results"
    page = payload["results"][0]
    page["orig_height"] = 605
    assert client.post(url, json=payload).status_code == 400
    page["orig_height"] = 600
    page["lines"][0]["text"] = " "
    assert client.post(url, json=payload).json()["saved"] == 0
    group = _classify(sid)
    calls = []
    def read(path, page_number):
        calls.append(path)
        return _ocr(["Invoice No. A12"])
    engine = SimpleNamespace(name="test", available=lambda: True, recognize_image=read)
    summary = pipeline.run_ocr_stage_for_group(group["id"], ocr_engine=engine)
    assert len(calls) == 1 and summary["engine"] == "test"
    page["lines"][0]["text"] = "Invoice No. A12"
    assert client.post(url, json=payload).status_code == 409


def test_scan_is_saved_before_background_job_and_uses_single_pass(client, monkeypatch):
    sid, _ = _upload()
    url = f"/api/sessions/{sid}"
    assert client.post(url + "/groups", json={"label": "Premature"}).status_code == 409
    fake = FakeAIClient(lambda *_: {"doc_type": "invoice_header", "page_number": 1, "total_pages": 1,
        "header": {"supplier_name": "Synthetic", "invoice_number": "A12"},
        "items": [{"source_page": 1, "item_name": "Item", "paid_quantity": "1"}]})
    monkeypatch.setattr(ai_client, "make_client", lambda: (fake, {**FAKE_CFG, "single_pass": True}))
    assert client.post(url + "/process").status_code == 202
    assert client.get(url + "/progress").json()["status"] == "done"
    assert client.get(url).json()["groups"][0]["items"][0]["item_name"] == "Item"
    assert fake.calls == 1


def test_owner_history_pagination_and_admin(client, monkeypatch):
    import json, os
    from test_pipeline import TEST_PASSWORD
    users_dict = json.loads(os.environ["AUTH_USERS_JSON"])
    users_dict["other"] = {"hash": auth.hash_password(TEST_PASSWORD), "name": "Other", "role": "operator"}
    users = json.dumps(users_dict)
    monkeypatch.setenv("AUTH_USERS_JSON", users)
    group = _conflict(client)
    _upload()
    first = client.get("/api/sessions?limit=1").json()
    second = client.get("/api/sessions?limit=1&offset=1").json()
    assert first["has_more"] and not second["has_more"]
    assert first["sessions"][0]["id"] != second["sessions"][0]["id"]
    other = TestClient(app)
    def login(role):
        updated = json.loads(users)
        updated["other"]["role"] = role
        monkeypatch.setenv("AUTH_USERS_JSON", json.dumps(updated))
        other.cookies.set(auth.SESSION_COOKIE_NAME, auth.create_session(dict(username="other", role=role, name="Other")))
    login("operator")
    assert not other.get("/api/sessions").json()["sessions"]
    url = "/api/sessions/" + group["session_id"]
    assert other.get(url).status_code == other.delete(url).status_code == 403
    assert other.get("/api/photos/" + group["pages"][0]["id"]).status_code == 403
    assert other.post("/api/groups/" + group["id"] + "/export").status_code == 403
    assert other.delete("/api/items/" + group["items"][0]["id"]).status_code == 403
    login("admin")
    assert other.get(url).status_code == 200


def test_manual_edits_survive_escalation(client):
    group = _read_rows(_scan(1))
    assert client.patch("/api/items/" + group["items"][0]["id"], json={"item_name":"Corrected"}).status_code == 200
    fake = FakeAIClient(lambda *_: {"items": [dict(item_name="replacement", source_page=1, paid_quantity="2")]})
    pipeline._maybe_escalate_groups(None, group["id"], fake, {
        **FAKE_CFG, "provider":"gemini", "escalation_model":"escalate", "dense_row_threshold":1})
    assert fake.calls == 0
    assert [r["item_name"] for r in db.get_group_detail(group["id"])["items"]] == ["Corrected"]


def _ocr(lines):
    return OcrPageResult(engine="demo", page_number=1, width=400, height=600, orig_width=400, orig_height=600,
        full_text="\n".join(lines), lines=[OcrLine(s, [10,y,250,y+20], [10,y,250,y+20], .95)
        for y,s in ((i*28,line) for i,line in enumerate(lines))])


def test_ocr_dates_fields_and_continuations():
    fields = critical_fields.find_labeled_field_bboxes(_ocr([
        "Buyer GSTIN: 27AAACM9401C1ZV", "Supplier GSTIN: 19AAACM9401C1ZV",
        "E-way Bill No. 123456789000", "Invoice No.", "A/029"]))
    assert fields["supplier_gstin"]["value"] == "19AAACM9401C1ZV"
    assert fields["buyer_gstin"]["value"] == "27AAACM9401C1ZV"
    assert fields["invoice_number"]["value"] == "A/029"
    assert critical_fields.parse_date_preserve_raw("31/02/2026")["normalized"] is None
    assert len(extract_table_rows_from_ocr(_ocr(["1 Test 30049015 12/28", "2 Example 30049095 11/28"]))) == 2


def test_batch_matching_and_decimal_accuracy():
    assert not pipeline._ocr_equal("mrp", "53.32", "5332")
    assert pipeline._ocr_equal("mrp", "53.32", "53.320")
    items = [dict(id=b, item_name="Same", batch_number=b) for b in ("1","2")]
    row = SimpleNamespace(source_page=1, item_name_raw="Same", batch_number_raw="2", row_number=None)
    assert pipeline._match_ocr_row(row, items, set())["id"] == "2"
    assert pipeline._match_ocr_row(row, items, {"1","2"}) is None
    assert score_extraction({"items":items},{"items":items})["row_recall"] == 1


def test_equal_invoice_numbers_do_not_assume_supplier():
    pages = [{"id": str(i), "upload_order": i, "identity": {
        "invoice_number": "001", "supplier_name": name, "supplier_gstin": gst}}
        for i,(name,gst) in enumerate([("Alpha","27AAACM9401C1ZV"),("Beta","19AAACM9401C1ZV"),(None,None)],1)]
    from itertools import permutations
    for order in permutations(pages):
        assert len(group_photos_by_identity([dict(page, upload_order=i) for i, page in enumerate(order)])) == 3


def test_spreadsheet_safe_and_exact_downloads():
    values = ["=1+1", "+SUM(1)", "@x", "-3.40", "0004"]
    sheet = load_workbook(io.BytesIO(csv_engine.render_xlsx_bytes(["=header"], [values]))).active
    assert sheet["A1"].data_type == sheet["A2"].data_type == "s"
    assert [c.value for c in sheet[2]] == values
    assert csv_engine.spreadsheet_cell("-3.40") == "-3.40"
    assert csv_engine.spreadsheet_cell("=1+1") == "'=1+1"
    raw = csv_engine.render_csv_bytes(["Header"], [values], exact=True)
    assert list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))[1] == values


def test_paddle_cell_boxes_are_aligned_before_detecting_columns():
    from backend.ocr.base import OcrWord
    page = _ocr([])
    page.engine = "paddleocr-js"
    for y, values in enumerate([["#", "Product", "Batch", "Qty", "MRP"],
                                ["1", "Alpha", "ABC", "2", "53.32"],
                                ["2", "Beta", "XYZ", "1", "50.00"]]):
        for x, value in enumerate(values):
            top = 30 * y + (x % 2)
            box = [x * 80, top, x * 80 + 50, top + 18]
            word = OcrWord(value, box, box, .9)
            page.lines.append(OcrLine(value, box, box, .9, [word]))
    rows = extract_table_rows_from_ocr(page)
    assert [(r.item_name_raw, r.batch_number_raw, r.mrp_raw) for r in rows] == [
        ("Alpha", "ABC", "53.32"), ("Beta", "XYZ", "50.00")]


def test_late_ocr_cannot_overwrite_a_new_header(client):
    import pytest
    from fastapi import HTTPException
    gid = _classify(_upload()[0])["id"]
    def read(path, page_number):
        res = client.patch(f"/api/groups/{gid}/header", json={"invoice_number":"NEW/1"})
        assert res.status_code == 200
        return _ocr(["Invoice No. OLD/1"])
    engine = SimpleNamespace(name="test", available=lambda: True, recognize_image=read)
    with pytest.raises(HTTPException) as err:
        pipeline.run_ocr_stage_for_group(gid, ocr_engine=engine)
    assert err.value.status_code == 409
    assert db.get_group_detail(gid)["header"]["invoice_number"] == "NEW/1"
    assert client.get(f"/api/groups/{gid}/evidence").json()["evidence"] == []


def test_old_disagreement_requires_review_after_restart_and_restore(client, monkeypatch, tmp_path):
    group = _conflict(client)
    gid = group["id"]
    with db.get_conn(write=True) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version='004_header_sync'")
        conn.execute("DELETE FROM validation_issues WHERE group_id=?", (gid,))
        conn.execute("UPDATE invoice_headers SET invoice_number_raw='OLD/1' WHERE group_id=?", (gid,))
        conn.execute("UPDATE invoice_groups SET status='approved' WHERE id=?", (gid,))
        conn.execute("UPDATE critical_field_evidence SET confirmed=1 WHERE group_id=? AND field_name='invoice_number'", (gid,))
    admin = TestClient(app)
    from test_pipeline import TEST_PASSWORD
    assert admin.post("/api/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).status_code == 200
    backup = admin.get("/api/backup/db")
    assert backup.status_code == 200
    restored = tmp_path / "restored.db"
    restored.write_bytes(backup.content)
    monkeypatch.setenv("MEDIFLOW_DB_PATH",str(restored))
    db.init_db()
    db.init_db()
    migrated = db.get_group_detail(gid)
    assert migrated["status"] == "review"
    assert migrated["header"]["invoice_number_raw"] == "A12"
    assert sorted(i["code"] for i in migrated["issues"]) == ["OCR_AI_CONFLICT", "OCR_HEADER_REVIEW"]
    assert client.post(f"/api/groups/{gid}/export").status_code == 409
    evidence = client.get(f"/api/groups/{gid}/evidence").json()["evidence"]
    ev = next(e for e in evidence if e["field_name"]=="invoice_number")
    assert not ev["confirmed"]
    assert client.get(ev["crop_url"]).status_code == 200
    assert client.get("/api/photos/" + group["pages"][0]["id"]).status_code == 200
    with db.get_conn() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_new_disagreement_revokes_approval_and_cannot_be_dismissed(client):
    group = _read_rows(_scan(1))
    gid = group["id"]
    _ack(client, group)
    assert client.post(f"/api/groups/{gid}/approve", json={}).status_code == 200
    engine = SimpleNamespace(name="test", available=lambda: True,
                             recognize_image=lambda *a, **kw: _ocr(["Invoice No. A/12"]))
    summary = pipeline.run_ocr_stage_for_group(gid,ocr_engine=engine)
    assert summary["conflicts"] >= 1
    assert db.get_group_detail(gid)["status"] == "review"
    assert client.post(f"/api/groups/{gid}/export").status_code == 409
