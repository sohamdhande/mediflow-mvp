from __future__ import annotations

import re
from typing import Any


def _norm(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).strip().casefold())


def row_duplicate_signature(item: dict[str, Any]) -> tuple[str, ...]:
    """
    Signature used ONLY to FLAG suspicious duplicates — NEVER to silently delete rows.

    Deliberately includes batch_number, expiry_date, pack, rate, quantity, and net_amount so:
    - Same medicine with DIFFERENT batch numbers => NOT flagged.
    - Same medicine with DIFFERENT rates => NOT flagged.
    - Identical batch/rate/qty/amount repeated => FLAGGED for operator review.
    """
    return (
        _norm(item.get("material_code") or item.get("item_name")),
        _norm(item.get("batch_number")),
        _norm(item.get("expiry_date")),
        _norm(item.get("pack")),
        _norm(item.get("purchase_rate") or item.get("billing_rate") or item.get("ptr")),
        _norm(item.get("paid_quantity") or item.get("invoice_quantity")),
        _norm(item.get("net_amount")),
    )


def flag_duplicate_items(items: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """
    Mutates items in-place to set is_duplicate_flag / duplicate_of_item_id.
    Never removes any item. Returns list of (item_id, duplicate_of_item_id) pairs.
    """
    seen: dict[tuple[str, ...], str] = {}
    flagged: list[tuple[str, str]] = []

    for item in items:
        item["is_duplicate_flag"] = False
        item["duplicate_of_item_id"] = None
        sig = row_duplicate_signature(item)
        # Need at least product identity and one distinguishing field (batch or amount or qty).
        if not sig[0] or not any(sig[1:]):
            continue
        prev_id = seen.get(sig)
        if prev_id is not None:
            item["is_duplicate_flag"] = True
            item["duplicate_of_item_id"] = prev_id
            flagged.append((item["id"], prev_id))
        else:
            seen[sig] = item["id"]
    return flagged

