"""Offline regression gate & scorecard for private, frozen invoice captures. Never calls an AI provider."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

TIER_MAP = {
    "supplier_gstin": "header_ids",
    "buyer_gstin": "header_ids",
    "invoice_number": "header_ids",
    "invoice_date": "header_ids",
    "due_date": "header_ids",
    "order_number": "header_ids",
    "irn": "header_ids",
    "batch_number": "batch_expiry",
    "expiry_date": "batch_expiry",
    "manufacturing_date": "batch_expiry",
    "paid_quantity": "quantities",
    "invoice_quantity": "quantities",
    "bonus_quantity": "quantities",
    "billing_rate": "prices_taxes_totals",
    "purchase_rate": "prices_taxes_totals",
    "ptr": "prices_taxes_totals",
    "pts": "prices_taxes_totals",
    "mrp": "prices_taxes_totals",
    "discount_percent": "prices_taxes_totals",
    "discount_amount": "prices_taxes_totals",
    "taxable_value": "prices_taxes_totals",
    "taxable_total": "prices_taxes_totals",
    "cgst_rate": "prices_taxes_totals",
    "cgst_amount": "prices_taxes_totals",
    "cgst_total": "prices_taxes_totals",
    "sgst_rate": "prices_taxes_totals",
    "sgst_amount": "prices_taxes_totals",
    "sgst_total": "prices_taxes_totals",
    "igst_rate": "prices_taxes_totals",
    "igst_amount": "prices_taxes_totals",
    "igst_total": "prices_taxes_totals",
    "round_off": "prices_taxes_totals",
    "net_amount": "prices_taxes_totals",
    "invoice_total": "prices_taxes_totals",
    "material_code": "item_code",
}


def grade(expected, actual):
    """Every supplied reference cell counts. Missing groups/rows cannot inflate accuracy."""
    from backend.validation import HEADER_AMOUNTS, ROW_AMOUNTS, to_decimal
    checked, wrong, silent, structural = 0, [], [], []
    wrong_details: list[dict] = []
    tier_totals: dict[str, dict[str, int]] = {}
    bills: list[dict] = []
    issue_counts: Counter[str] = Counter()
    for g in actual["groups"]:
        for iss in g["issues"]:
            if not iss.get("acknowledged"):
                issue_counts[iss.get("code", "UNKNOWN")] += 1

    groups = list(actual["groups"])
    for index, ref in enumerate(expected):
        key = f"invoice-{index + 1}"
        matches = [g for g in groups if g["header"].get("invoice_number") == ref["header"]["invoice_number"]]
        if len(matches) != 1:
            structural.append(key + ".identity")
            bills.append({
                "bill": key,
                "status": "missing",
                "would_auto_approve": False,
                "wrong_count": 0,
                "wrong_auto_approved": 0,
                "open_issues": 0,
                "issue_codes": [],
                "missing_pages": [],
                "row_count_expected": len(ref["items"]),
                "row_count_got": 0,
                "clicks_simulated": 0,
            })
            continue
        group = matches[0]
        groups.remove(group)
        if group["missing_pages"] != ref.get("missing_pages", []):
            structural.append(key + ".pages")
        if len(ref["items"]) != len(group["items"]):
            structural.append(key + ".row_count")

        open_issues = [i for i in group["issues"] if not i.get("acknowledged")]
        # Strict pre-Phase-3 shadow proxy: clean verified bill with zero open issues and complete pages.
        would_auto_approve = (
            group.get("status") == "verified"
            and not open_issues
            and not group.get("missing_pages")
            and bool(group.get("items"))
        )
        bill_wrong = 0

        def compare(reference, found, amounts, path):
            nonlocal checked, bill_wrong
            for field, target in reference.items():
                checked += 1
                tier = TIER_MAP.get(field, "other")
                bucket = tier_totals.setdefault(tier, {"checked": 0, "wrong": 0})
                bucket["checked"] += 1
                value = found.get(field)
                ok = value == target
                if field in amounts and target is not None:
                    ok = to_decimal(target) is not None and to_decimal(target) == to_decimal(value)
                if not ok:
                    bill_wrong += 1
                    bucket["wrong"] += 1
                    fpath = path + "." + field
                    wrong.append(fpath)
                    flagged = any(
                        i.get("item_id") == found.get("id")
                        and i.get("field") == field
                        and not i.get("acknowledged")
                        for i in group["issues"]
                    )
                    if not flagged:
                        silent.append(fpath)
                    wrong_details.append({
                        "path": fpath,
                        "tier": tier,
                        "expected": target,
                        "got": value,
                        "flagged": flagged,
                        "auto_approved": would_auto_approve,
                    })

        compare(ref["header"], {**group["header"], "id": None}, HEADER_AMOUNTS, key)
        for n, row in enumerate(ref["items"]):
            found = group["items"][n] if n < len(group["items"]) else {}
            compare(row, found, ROW_AMOUNTS, f"{key}.row-{n+1}")

        bills.append({
            "bill": key,
            "status": group.get("status"),
            "would_auto_approve": would_auto_approve,
            "wrong_count": bill_wrong,
            "wrong_auto_approved": bill_wrong if would_auto_approve else 0,
            "open_issues": len(open_issues),
            "issue_codes": [i.get("code", "UNKNOWN") for i in open_issues],
            "missing_pages": list(group.get("missing_pages") or []),
            "row_count_expected": len(ref["items"]),
            "row_count_got": len(group["items"]),
            "clicks_simulated": 2 if would_auto_approve else 2 + len(open_issues),
        })

    if groups:
        structural.append("unexpected_groups")

    by_tier = {
        tier: {
            "checked": b["checked"],
            "wrong": b["wrong"],
            "accuracy": (b["checked"] - b["wrong"]) / b["checked"] if b["checked"] else 1.0,
        }
        for tier, b in sorted(tier_totals.items())
    }
    total_bills = len(expected)
    auto_count = sum(1 for b in bills if b["would_auto_approve"])
    non_auto = [b for b in bills if not b["would_auto_approve"]]
    wrong_auto_approved = sum(b["wrong_auto_approved"] for b in bills)
    review_burden = (
        round(sum(b["open_issues"] for b in non_auto) / len(non_auto), 2)
        if non_auto else 0.0
    )
    return dict(
        checked=checked,
        wrong=wrong,
        wrong_details=wrong_details,
        silent=silent,
        structural=structural,
        accuracy=(checked - len(wrong)) / checked if checked else 0,
        by_tier=by_tier,
        open_issues=sum(len([i for i in g["issues"] if not i.get("acknowledged")]) for g in actual["groups"]),
        issue_counts=dict(sorted(issue_counts.items())),
        would_auto_approve=auto_count,
        auto_approval_rate=round(auto_count / total_bills, 4) if total_bills else 0.0,
        wrong_auto_approved=wrong_auto_approved,
        review_burden=review_burden,
        clicks_simulated=sum(b["clicks_simulated"] for b in bills),
        bills=bills,
    )


def run(root, mode):
    from backend import config, db, pipeline, row_reread
    from backend.ai_client import AIExtractionError
    from test_pipeline import FAKE_CFG, FakeAIClient, TEST_PASSWORD, TEST_USERS_JSON, TestClient, app
    config.DATA_DIR = Path(os.environ["MEDIFLOW_DATA_DIR"]).resolve()
    config.DB_PATH = Path(os.environ["MEDIFLOW_DB_PATH"]).resolve()
    config.PHOTOS_DIR = config.DATA_DIR / "photos"
    config.ORIGINALS_DIR = config.PHOTOS_DIR / "originals"
    config.ENHANCED_DIR = config.PHOTOS_DIR / "enhanced"
    config.EXPORTS_DIR = config.DATA_DIR / "exports"
    db.init_db()
    os.environ["AUTH_USERS_JSON"] = TEST_USERS_JSON
    client = TestClient(app)
    assert client.post("/api/auth/login", json=dict(username="tester", password=TEST_PASSWORD)).status_code == 200
    raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    fingerprint = hashlib.sha256(raw)
    # Compare modes on the same frozen inputs, including all cached model responses.
    for relative in sorted({p[m] for p in manifest["pages"] for m in ("grid", "legacy") if m in p}
                           | {p.name for p in root.glob("*.row.json")}):
        fingerprint.update(hashlib.sha256((root / relative).read_bytes()).digest())
    files, reads = [], {}
    for page in manifest["pages"]:
        image = (root / page["image"]).read_bytes()
        digest = hashlib.sha256(image).hexdigest()
        if digest != page["sha256"]:
            raise ValueError("A frozen input photo changed")
        files.append((page["image"], "image/jpeg", image))
        reads[digest] = json.loads((root / page[mode]).read_text())
    t0 = time.perf_counter()
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    t1 = time.perf_counter()
    if manifest.get("ocr"):
        ocr = (root / manifest["ocr"]).read_bytes()
        fingerprint.update(ocr)
        client.post(f"/api/sessions/{sid}/ocr-results", json=json.loads(ocr)).raise_for_status()
    t2 = time.perf_counter()
    crop_calls = 0
    crop_hits = 0
    crop_tokens = 0

    def saved_crop(client, settings, raw, cols, row_hint=""):
        nonlocal crop_calls, crop_hits, crop_tokens
        crop_calls += 1
        path = root / (hashlib.sha256(raw).hexdigest() + ".row.json")
        if not path.is_file():
            raise AIExtractionError("No stored crop")
        crop_hits += 1
        payload = json.loads(path.read_text())
        if isinstance(payload, list) and len(payload) == 2 and isinstance(payload[1], int):
            return payload[0], payload[1]
        return payload, 0

    page_calls = 0
    original = pipeline._read_page

    def read(photo, client, cfg):
        nonlocal page_calls
        page_calls += 1
        return original(photo, FakeAIClient(lambda *_: reads[photo["sha256"]]), cfg)

    cfg = dict(FAKE_CFG, single_pass=True, extraction_mode=mode, row_rereads=3 if mode == "grid" else 0)
    fake = FakeAIClient(lambda *_: RuntimeError("Unexpected provider request"))
    with patch.object(pipeline, "_read_page", read), patch("backend.ai_client.make_client", side_effect=AssertionError):
        pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=cfg, read_items=True)
        t3 = time.perf_counter()
        with patch.object(row_reread, "read_crop", saved_crop):
            actual = pipeline.extract_session(sid, ai_client=fake, ai_cfg=cfg)
        t4 = time.perf_counter()
    with db.get_conn() as conn:
        tok = conn.execute(
            """SELECT COALESCE(SUM(b.prompt_tokens), 0), COALESCE(SUM(b.completion_tokens), 0)
               FROM extraction_batches b JOIN invoice_groups g ON g.id=b.group_id WHERE g.session_id=?""",
            (sid,),
        ).fetchone()
    latency_ms = {
        "ingest": round((t1 - t0) * 1000),
        "ocr_post": round((t2 - t1) * 1000),
        "classify": round((t3 - t2) * 1000),
        "extract": round((t4 - t3) * 1000),
        "total": round((t4 - t0) * 1000),
    }
    return dict(
        grade(manifest["expected"], actual),
        fixture=fingerprint.hexdigest(),
        mode=mode,
        latency_ms=latency_ms,
        ai_calls={
            "page_calls": page_calls,
            "crop_calls": crop_calls,
            "crop_hits": crop_hits,
            "total_calls": page_calls + crop_calls,
            "prompt_tokens": int(tok[0] or 0),
            "completion_tokens": int(tok[1] or 0) + crop_tokens,
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=Path(os.getenv("MEDIFLOW_FIXTURES_DIR", "tests/local_fixtures")))
    parser.add_argument("--mode", choices=["legacy", "grid"], default="legacy")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--save-baseline", type=Path)
    parser.add_argument("--save-scorecard", type=Path)
    parser.add_argument("--min-accuracy", type=float, default=1.)
    args = parser.parse_args()
    if not (args.fixtures / "manifest.json").is_file():
        parser.error("Missing private invoice captures. Supply --fixtures with a directory containing manifest.json.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as temp:
        os.environ.update(MEDIFLOW_DATA_DIR=temp, MEDIFLOW_DB_PATH=str(Path(temp)/"offline.db"),
                          PYTHON_DOTENV_DISABLED="1", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
                          AUTH_COOKIE_SECURE="false", AI_MAX_CONCURRENCY="1")
        report = run(args.fixtures, args.mode)
    print(json.dumps(report, indent=2))
    out_path = args.save_scorecard or args.save_baseline
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2))
    if args.baseline:
        old = json.loads(args.baseline.read_text())
        if old["fixture"] != report["fixture"] or set(report["wrong"]) - set(old["wrong"]):
            return 1
        if report["wrong_auto_approved"] > 0 or report["accuracy"] < old["accuracy"]:
            return 1
    return int(bool(
        report["structural"]
        or report["silent"]
        or report["wrong_auto_approved"] > 0
        or report["accuracy"] < args.min_accuracy
    ))


if __name__ == "__main__":
    raise SystemExit(main())
