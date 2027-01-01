"""Independent OCR & extraction accuracy benchmark for MediFlow v0.4.

Measures:
  - Character Error Rate (CER) for identifiers
  - Exact-match accuracy for invoice_number, supplier_gstin, buyer_gstin, batch_number, expiry_date, quantities, amounts
  - Medicine row precision, recall, duplicate-row rate, missing-row rate
  - Invoice total reconciliation

Usage:
    python tests/benchmark_ocr.py <image_path> [--engine tesseract|paddle]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.ocr import (
    detect_layout_regions,
    extract_labeled_fields,
    extract_table_rows_from_ocr,
    get_ocr_adapter,
)


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def character_error_rate(expected: str, actual: str) -> float:
    exp = expected or ""
    act = actual or ""
    if not exp:
        return 0.0 if not act else 1.0
    return round(levenshtein(exp, act) / len(exp), 4)


def score_extraction(truth: dict[str, Any], extracted: dict[str, Any]) -> dict[str, Any]:
    id_fields = ("invoice_number", "supplier_gstin", "buyer_gstin")
    header_scores: dict[str, dict[str, Any]] = {}
    for f in id_fields:
        exp = str(truth.get("header", {}).get(f) or "")
        act = str(extracted.get("header", {}).get(f) or "")
        header_scores[f] = {
            "expected": exp,
            "actual": act,
            "exact_match": exp == act,
            "cer": character_error_rate(exp, act),
        }

    exp_rows = truth.get("items") or []
    act_rows = extracted.get("items") or []
    matched = 0
    seen_exp: set[int] = set()
    dup_count = 0
    batch_hits = 0
    expiry_hits = 0
    hits = {k: 0 for k in ("invoice_quantity", "paid_quantity", "bonus_quantity", "net_amount")}
    for act in act_rows:
        act_name = (act.get("item_name_raw") or act.get("item_name") or "").strip().lower()
        def rank(exp):
            return sum(bool(act.get(k) or act.get(k + "_raw")) and
                       (act.get(k) or act.get(k + "_raw")) == (exp.get(k) or exp.get(k + "_raw"))
                       for k in ("source_page", "row_number", "batch_number", "expiry_date"))
        matches = [idx for idx, exp in enumerate(exp_rows) if act_name and act_name ==
                   (exp.get("item_name_raw") or exp.get("item_name") or "").strip().lower()]
        unused = [i for i in matches if i not in seen_exp]
        if not unused:
            dup_count += bool(matches)
            continue
        found_idx = max(unused, key=lambda i: rank(exp_rows[i]))
        seen_exp.add(found_idx)
        matched += 1
        exp = exp_rows[found_idx]
        for key in hits:
            expected = exp.get(key + "_raw", exp.get(key))
            if expected is not None and act.get(key + "_raw", act.get(key)) == expected:
                hits[key] += 1
        if (act.get("batch_number_raw") or act.get("batch_number")) == (exp.get("batch_number_raw") or exp.get("batch_number")):
            batch_hits += 1
        if (act.get("expiry_date_raw") or act.get("expiry_date")) == (exp.get("expiry_date_raw") or exp.get("expiry_date")):
            expiry_hits += 1

    precision = round(matched / len(act_rows), 4) if act_rows else 0.0
    recall = round(matched / len(exp_rows), 4) if exp_rows else 0.0
    missing_rows = max(0, len(exp_rows) - matched)
    return {
        "headers": header_scores,
        "row_field_exact_hits": hits,
        "invoice_total_exact": truth.get("header", {}).get("invoice_total") is not None and
            truth["header"]["invoice_total"] == extracted.get("header", {}).get("invoice_total"),
        "rows_expected": len(exp_rows),
        "rows_extracted": len(act_rows),
        "rows_matched": matched,
        "missing_rows": missing_rows,
        "duplicate_rows": dup_count,
        "row_precision": precision,
        "row_recall": recall,
        "batch_exact_accuracy": round(batch_hits / matched, 4) if matched else 0.0,
        "expiry_exact_accuracy": round(expiry_hits / matched, 4) if matched else 0.0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--engine", default="tesseract", choices=("tesseract", "paddle", "none"))
    args = parser.parse_args()
    if not args.image.is_file():
        raise SystemExit(f"Image not found: {args.image}")
    adapter = get_ocr_adapter(args.engine)
    ocr_result = adapter.recognize_image(args.image, page_number=1)
    regions = detect_layout_regions(ocr_result)
    fields = extract_labeled_fields(ocr_result)
    rows = extract_table_rows_from_ocr(ocr_result)
    print(json.dumps({
        "engine_used": ocr_result.engine,
        "lines_detected": len(ocr_result.lines),
        "regions": [{"type": r.region_type, "lines": len(r.lines)} for r in regions],
        "labeled_fields": fields,
        "table_rows_extracted": len(rows),
        "sample_rows": [r.to_dict() for r in rows[:3]],
        "warnings": ocr_result.warnings,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

