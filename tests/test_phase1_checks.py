"""Phase 1 tests: scorecard metrics and pending-check root-cause fixes."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from backend import ai_client, column_mapper as mapper, db, pipeline, row_reread
from backend.schemas import MedicineBatchResponse, TableGridResponse
from backend.validation import validate_group
from benchmark_golden import grade
from test_pipeline import FAKE_CFG, FakeAIClient, client, isolated_env, make_jpeg


def _base_group(items, *, header=None, pages=None, batches=None):
    return validate_group(
        group={"id": "g1", "is_non_invoice": False, "expected_total_pages": None},
        header=header or {
            "supplier_name": "Alpha Pharma",
            "supplier_gstin": "27AAACZ1513C1ZT",
            "buyer_name": "Beta Store",
            "invoice_number": "INV/1",
            "invoice_date": "02/01/2027",
            "taxable_total": "100.00",
            "invoice_total": "105.00",
        },
        pages=pages or [{"id": "p1", "page_order": 1, "role": "invoice_page", "identity": {}}],
        batches=batches or [{"batch_index": 0, "status": "succeeded", "page_numbers": [1]}],
        items=items,
    )


def test_both_intra_and_inter_tax_blocks_and_suppresses_sum_mismatch():
    item = {
        "id": "i1", "item_name": "Med A", "batch_number": "B1", "expiry_date": "12/2028",
        "paid_quantity": "1", "billing_rate": "100.00", "taxable_value": "100.00",
        "cgst_amount": "2.50", "sgst_amount": "2.50", "igst_amount": "5.00", "net_amount": "105.00",
    }
    status, issues, _ = _base_group([item])
    codes = [i["code"] for i in issues]
    assert status == "error"
    assert "BOTH_INTRA_AND_INTER_TAX" in codes
    assert "ITEM_TAX_SUM_MISMATCH" not in codes
    assert item["row_status"] == "error"

    hdr_status, hdr_issues, _ = _base_group(
        [{**item, "igst_amount": None}],
        header={
            "supplier_name": "Alpha", "supplier_gstin": "27AAACZ1513C1ZT", "buyer_name": "Beta",
            "invoice_number": "INV/2", "invoice_date": "02/01/2027",
            "cgst_total": "2.50", "sgst_total": "2.50", "igst_total": "5.00", "invoice_total": "105.00",
        },
    )
    assert hdr_status == "error"
    assert any(i["code"] == "BOTH_INTRA_AND_INTER_TAX" and i["field"] == "igst_total" for i in hdr_issues)


def test_discounted_tax_base_reduces_false_mismatches_without_hiding_errors():
    ok_item = {
        "id": "i1", "item_name": "Med B", "batch_number": "B2", "expiry_date": "12/2028",
        "paid_quantity": "2", "billing_rate": "100.00", "ptr": "100.00", "discount_amount": "20.00",
        "taxable_value": "200.00", "cgst_rate": "2.50", "cgst_amount": "4.50",
        "sgst_rate": "2.50", "sgst_amount": "4.50", "net_amount": "189.00",
    }
    status, issues, _ = _base_group(
        [ok_item],
        header={
            "supplier_name": "Alpha", "supplier_gstin": "27AAACZ1513C1ZT", "buyer_name": "Beta",
            "invoice_number": "INV/3", "invoice_date": "02/01/2027",
            "taxable_total": "180.00", "cgst_total": "4.50", "sgst_total": "4.50", "invoice_total": "189.00",
        },
    )
    assert status == "verified", issues
    assert not any(i["code"] in ("TAX_RATE_MISMATCH", "ITEM_TAX_SUM_MISMATCH") for i in issues)

    bad_item = {**ok_item, "cgst_amount": "9.99", "sgst_amount": "9.99", "net_amount": "195.00"}
    bad_status, bad_issues, _ = _base_group([bad_item])
    assert bad_status != "verified"
    assert any(i["code"] in ("TAX_RATE_MISMATCH", "ITEM_TAX_SUM_MISMATCH") for i in bad_issues)


def test_invoice_quantity_promotion_requires_strict_proof():
    base = dict(
        doc_type="invoice_header", page_number="1/1",
        header=dict(supplier_name="S", invoice_number="1", taxable_total="108", invoice_total="108"),
        table_headers=["Description", "Batch", "Invoice Qty", "Rate", "Disc Amt", "Taxable Value"],
        rows=[["Med A", "B1", "2", "60", "12", "108"]],
    )
    # Clean single-page grid, no free/scheme cue, line & header totals agree -> promoted.
    grid = TableGridResponse.model_validate(base)
    assert mapper.convert(grid, mapper.map_header_titles(grid.table_headers)).items[0].paid_quantity == "2"

    # Free column present (even blank) -> NEVER promoted.
    with_free = {**base, "table_headers": base["table_headers"] + ["Free"], "rows": [base["rows"][0] + [None]]}
    g_free = TableGridResponse.model_validate(with_free)
    assert mapper.convert(g_free, mapper.map_header_titles(g_free.table_headers)).items[0].paid_quantity is None

    # Scheme wording in item name -> NEVER promoted.
    with_scheme = {**base, "rows": [["Med A 10+2 scheme", "B1", "2", "60", "12", "108"]]}
    g_sch = TableGridResponse.model_validate(with_scheme)
    assert mapper.convert(g_sch, mapper.map_header_titles(g_sch.table_headers)).items[0].paid_quantity is None

    # Line math disagrees -> NEVER promoted.
    bad_math = {**base, "rows": [["Med A", "B1", "2", "60", "0", "108"]]}
    g_bad = TableGridResponse.model_validate(bad_math)
    assert mapper.convert(g_bad, mapper.map_header_titles(g_bad.table_headers)).items[0].paid_quantity is None


def test_group_quantity_promotion_multipage_and_respects_manual_edit(isolated_env):
    sid, _ = pipeline.create_session_with_photos(files=[("p1.jpg", "image/jpeg", make_jpeg(marker=11))], created_by="tester")
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        pid = conn.execute("SELECT id FROM uploaded_photos WHERE session_id=?", (sid,)).fetchone()[0]
        conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?", (
            db.json_dumps({"printed_quantity": "5", "layout": {"titles": ["Description", "Invoice Qty", "Rate", "Taxable"], "keys": ["item_name", "invoice_quantity", "billing_rate", "taxable_value"]}}),
            pid,
        ))
        conn.execute("INSERT INTO invoice_groups (id, session_id, label, status, created_at, updated_at) VALUES ('g_mp', ?, 'MP', 'review', ?, ?)", (sid, now, now))
        conn.execute("INSERT INTO invoice_pages (id, group_id, photo_id, page_order, role) VALUES ('ip1', 'g_mp', ?, 1, 'invoice_page')", (pid,))
        conn.execute("INSERT INTO invoice_headers (group_id, taxable_total, updated_at) VALUES ('g_mp', '250', ?)", (now,))
        conn.execute("INSERT INTO medicine_items (id, group_id, item_name, invoice_quantity, billing_rate, taxable_value, manually_edited, updated_at) VALUES ('i_auto', 'g_mp', 'A', '2', '50', '100', 0, ?)", (now,))
        conn.execute("INSERT INTO medicine_items (id, group_id, item_name, invoice_quantity, billing_rate, taxable_value, manually_edited, updated_at) VALUES ('i_man', 'g_mp', 'B', '3', '50', '150', 1, ?)", (now,))
        assert mapper.promote_group_quantities(conn, "g_mp") == 1
        assert conn.execute("SELECT paid_quantity FROM medicine_items WHERE id='i_auto'").fetchone()[0] == "2"
        assert conn.execute("SELECT paid_quantity FROM medicine_items WHERE id='i_man'").fetchone()[0] is None

        # Wrong printed_quantity blocks promotion.
        conn.execute("UPDATE medicine_items SET paid_quantity=NULL WHERE id='i_auto'")
        conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?", (
            db.json_dumps({"printed_quantity": "9", "layout": {"titles": ["Description", "Invoice Qty", "Rate", "Taxable"], "keys": ["item_name", "invoice_quantity", "billing_rate", "taxable_value"]}}),
            pid,
        ))
        assert mapper.promote_group_quantities(conn, "g_mp") == 0


def test_nonblocking_rate_limit_and_gemini_truncation_retry():
    rl_exc = RuntimeError("rate limit 429")
    rl_exc.status_code = 429
    rl_exc.response = SimpleNamespace(headers={"retry-after": "15"})
    def fail_rl(**_kwargs):
        raise rl_exc
    c = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail_rl)))
    t0 = time.monotonic()
    with pytest.raises(ai_client.AIExtractionError) as info:
        ai_client.call_json_completion(c, {**FAKE_CFG, "max_retries": 2}, system_prompt="s", user_content="u", schema_cls=MedicineBatchResponse)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0  # Must NOT sleep 15s inside worker thread.
    assert info.value.retryable is True
    assert info.value.http_status == 429
    assert info.value.retry_after_seconds == pytest.approx(15.5)

    # ordered_jobs retries off-thread while sibling finishes immediately in original order.
    started_second = threading.Event()
    calls = {"a": 0, "b": 0}
    def worker(job):
        calls[job] += 1
        if job == "a" and calls["a"] == 1:
            raise ai_client.AIExtractionError("429", retryable=True, retry_after_seconds=0.15)
        if job == "b":
            started_second.set()
        return f"ok-{job}"
    out = ai_client.ordered_jobs(worker, ["a", "b"])
    assert started_second.is_set()
    assert out == ["ok-a", "ok-b"]
    assert calls == {"a": 2, "b": 1}

    # Gemini truncation retries once (doubling cap when thinking already off), preserving groq non-retry.
    gem_calls = []
    def gem_create(**kwargs):
        gem_calls.append(kwargs["max_tokens"])
        if len(gem_calls) == 1:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"items":'), finish_reason="length")])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"items":[]}'), finish_reason="stop")], usage=None)
    gem_c = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=gem_create)))
    _, meta = ai_client.call_json_completion(
        gem_c,
        {"provider": "gemini", "model": "gemini-2.5-flash", "max_retries": 1, "max_completion_tokens": 4096, "effort_override": "none"},
        system_prompt="s", user_content="u", schema_cls=MedicineBatchResponse,
    )
    assert gem_calls == [4096, 8192]
    assert meta["finish_reason"] == "stop"


def test_reread_cap_missing_pages_guidance_and_scorecard(client, isolated_env):
    # Config cap is respected directly (not silently expanded to len(pages)=6).
    assert row_reread.effective_reread_limit({"row_rereads": 3}) == 3
    assert row_reread.effective_reread_limit({"row_rereads": 0}) == 0
    assert client.get("/api/health").json()["row_rereads"] == 3

    # Clearer MISSING_PAGES message.
    _, issues, _ = _base_group(
        [{"id": "i1", "item_name": "Med", "batch_number": "B1", "expiry_date": "12/2028", "paid_quantity": "1"}],
        pages=[{"id": "p1", "page_order": 1, "printed_page_number": 1, "printed_total_pages": 2, "role": "invoice_page", "identity": {}}],
    )
    mp = next(i for i in issues if i["code"] == "MISSING_PAGES")
    assert "Add the missing page(s)" in mp["message"]

    # Scorecard detects wrong auto-approved bills cleanly.
    expected = [{"header": {"invoice_number": "A/1", "invoice_total": "100.00"}, "missing_pages": [], "items": [{"batch_number": "B1"}]}]
    actual = {"groups": [{"id": "g1", "status": "verified", "missing_pages": [], "issues": [], "header": {"invoice_number": "A/1", "invoice_total": "100.00"}, "items": [{"id": "i1", "batch_number": "B9"}]}]}
    card = grade(expected, actual)
    assert card["wrong_auto_approved"] == 1
    assert card["would_auto_approve"] == 1
    assert card["by_tier"]["batch_expiry"]["wrong"] == 1
    assert card["clicks_simulated"] == 2

