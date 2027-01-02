from __future__ import annotations

import re
from typing import Any


def norm_gstin(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def norm_invoice_no(value: str | None) -> str:
    if not value:
        return ""
    # Preserve significant separators ('/', '-') and case-normalized chars so
    # 'ZIPU019157/29' never silently collapses into 'ZIPU01915729'.
    return re.sub(r"\s+", "", value.upper())


def norm_name(value: str | None) -> str:
    if not value:
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    # Strip common legal suffixes for soft name comparison only.
    cleaned = re.sub(r"\b(ltd|limited|pvt|private|pharma|pharmaceuticals|healthcare|india|co|company)\b", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def norm_date(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", value.strip().lower())


def _is_non_invoice(doc_type: str | None) -> bool:
    return (doc_type or "").lower() in ("unrelated", "delivery_doc")


def group_photos_by_identity(photos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Deterministic invoice identity grouping engine.

    Rules implemented:
    A. Same supplier GSTIN + same invoice number + compatible date => strong merge.
    B. Different supplier GSTIN => NEVER merge.
    C. Different invoice number => NEVER merge.
    D. Conflicting identities => NEVER merge automatically.
    E. Missing invoice number => uncertain group requiring operator review (unless clear continuation).
    F. Continuation/headerless page attaches only when supplier identity & page sequence support it
       (e.g. printed page N of M matching an existing group, or immediately following a single unambiguous group).
    G. Duplicate uploaded photos (matching is_duplicate_of) are kept visible in their group metadata
       so they can be flagged, never silently dropped or double-extracted.
    """
    groups: list[dict[str, Any]] = []
    non_invoice_photos: list[dict[str, Any]] = []

    def _new_group(photo: dict[str, Any], identity: dict[str, Any], reason: str, confidence: float) -> dict[str, Any]:
        sup_gstin = norm_gstin(identity.get("supplier_gstin"))
        inv_no = norm_invoice_no(identity.get("invoice_number"))
        sup_name = (identity.get("supplier_name") or "").strip()
        label = sup_name or "Unidentified invoice"
        if identity.get("invoice_number"):
            label = f"{label} · {identity['invoice_number'].strip()}"
        total_pages = identity.get("total_pages")
        if total_pages is not None:
            try:
                total_pages = int(total_pages)
            except (TypeError, ValueError):
                total_pages = None
        grp = {
            "label": label,
            "supplier_name": sup_name or None,
            "supplier_gstin": sup_gstin or None,
            "invoice_number": identity.get("invoice_number"),
            "invoice_number_norm": inv_no or None,
            "invoice_date": identity.get("invoice_date"),
            "invoice_date_norm": norm_date(identity.get("invoice_date")) or None,
            "buyer_name": identity.get("buyer_name"),
            "buyer_gstin": norm_gstin(identity.get("buyer_gstin")) or None,
            "order_number": identity.get("order_number"),
            "irn": identity.get("irn"),
            "expected_total_pages": total_pages,
            "grouping_confidence": confidence,
            "grouping_reason": reason,
            "is_non_invoice": False,
            "photos": [photo],
        }
        groups.append(grp)
        return grp

    def _can_merge(grp: dict[str, Any], identity: dict[str, Any]) -> tuple[bool, float, str]:
        p_gstin = norm_gstin(identity.get("supplier_gstin"))
        p_inv = norm_invoice_no(identity.get("invoice_number"))
        p_date = norm_date(identity.get("invoice_date"))
        p_name = norm_name(identity.get("supplier_name"))
        g_gstin = grp["supplier_gstin"] or ""
        g_inv = grp["invoice_number_norm"] or ""
        g_date = grp["invoice_date_norm"] or ""
        g_name = norm_name(grp["supplier_name"])

        # Rule B: Different supplier GSTIN => separate invoices.
        if g_gstin and p_gstin and g_gstin != p_gstin:
            return False, 0.0, "Different supplier GSTIN"

        # Rule C: Different invoice numbers => separate invoices.
        if g_inv and p_inv and g_inv != p_inv:
            return False, 0.0, "Different invoice number"

        # Rule D: Conflicting non-empty dates when invoice number missing.
        if g_date and p_date and g_date != p_date and not (g_gstin and p_gstin and g_inv and p_inv):
            return False, 0.0, "Conflicting invoice date"

        # Rule A: Same supplier GSTIN + same invoice number.
        if g_gstin and p_gstin and g_gstin == p_gstin and g_inv and p_inv and g_inv == p_inv:
            if not g_date or not p_date or g_date == p_date:
                return True, 0.98, "Matched supplier GSTIN, invoice number, and date"
            return False, 0.0, "Same GSTIN/invoice number but conflicting dates"

        # Strong name + invoice number match when one side lacks GSTIN.
        if g_inv and p_inv and g_inv == p_inv and (
            (g_name and p_name and g_name == p_name) or (not g_gstin or not p_gstin)
        ):
            # Allow substring match (e.g. clipped edge "KIND" vs "MANKIND") when invoice number matches and one GSTIN is missing.
            names_compatible = (
                not g_name
                or not p_name
                or g_name == p_name
                or ((not g_gstin or not p_gstin) and (g_name in p_name or p_name in g_name))
            )
            if not names_compatible:
                return False, 0.0, "Conflicting supplier names"
            return True, 0.85, "Matched invoice number and compatible supplier"

        return False, 0.0, "Insufficient identity match"

    # Sort by upload order so continuation pages attach after their leading page.
    ordered_photos = sorted(photos, key=lambda p: p.get("upload_order", 0))
    # A page with only a number can appear before either supplier. Check the
    # entire upload before allowing it to influence a stronger group.
    identities = [p.get("identity") or {} for p in ordered_photos
                  if not p.get("is_duplicate_of") and not _is_non_invoice(
                      (p.get("doc_type") or (p.get("identity") or {}).get("doc_type") or "unknown").lower())]
    ambiguous_groups = set()
    last_invoice_group: dict[str, Any] | None = None

    for photo in ordered_photos:
        if photo.get("is_duplicate_of"):
            continue
        identity = photo.get("identity") or {}
        doc_type = (photo.get("doc_type") or identity.get("doc_type") or "unknown").lower()

        if _is_non_invoice(doc_type):
            non_invoice_photos.append(photo)
            last_invoice_group = None
            continue

        number = norm_invoice_no(identity.get("invoice_number"))
        if number and not norm_gstin(identity.get("supplier_gstin")):
            name = norm_name(identity.get("supplier_name"))
            candidates = [other for other in identities if norm_invoice_no(other.get("invoice_number")) == number
                          and (not name or not norm_name(other.get("supplier_name"))
                               or name == norm_name(other.get("supplier_name")))]
            suppliers = {norm_gstin(c.get("supplier_gstin")) for c in candidates} - {""}
            names = {norm_name(c.get("supplier_name")) for c in candidates} - {""}
            if len(suppliers) > 1 or (not suppliers and len(names) > 1):
                separate = _new_group(photo, identity, "Multiple possible suppliers. Check page assignment.", 0.4)
                ambiguous_groups.add(id(separate))
                last_invoice_group = None
                continue

        # Try exact/strong identity match first.
        matched_grp = None
        best_conf = 0.0
        best_reason = ""
        tied = False
        for grp in groups:
            if id(grp) in ambiguous_groups:
                continue
            ok, conf, reason = _can_merge(grp, identity)
            if ok and conf == best_conf:
                tied = True
            if ok and conf > best_conf:
                tied = False
                matched_grp = grp
                best_conf = conf
                best_reason = reason

        if tied:
            separate = _new_group(photo, identity, "Multiple possible invoices. Check the supplier and page assignment.", 0.4)
            ambiguous_groups.add(id(separate))
            last_invoice_group = None
            continue
        if matched_grp is not None:
            matched_grp["photos"].append(photo)
            matched_grp["grouping_confidence"] = min(matched_grp["grouping_confidence"], best_conf)
            # Fill missing header fields only (never overwrite conflicting existing values).
            for field in ("supplier_name", "supplier_gstin", "invoice_number", "invoice_date", "buyer_name", "buyer_gstin", "order_number", "irn"):
                if not matched_grp.get(field) and identity.get(field):
                    matched_grp[field] = norm_gstin(identity[field]) if field.endswith("gstin") else identity[field]
            if matched_grp.get("invoice_number") and not matched_grp.get("invoice_number_norm"):
                matched_grp["invoice_number_norm"] = norm_invoice_no(matched_grp["invoice_number"])
            matched_grp["invoice_date_norm"] = norm_date(matched_grp.get("invoice_date"))
            if not matched_grp.get("expected_total_pages") and identity.get("total_pages"):
                try:
                    matched_grp["expected_total_pages"] = int(identity["total_pages"])
                except (TypeError, ValueError):
                    pass
            last_invoice_group = matched_grp
            continue

        # Rule F: Headerless continuation / totals / signature footer page.
        p_inv = norm_invoice_no(identity.get("invoice_number"))
        p_gstin = norm_gstin(identity.get("supplier_gstin"))
        p_page = identity.get("page_number")
        p_total = identity.get("total_pages")
        is_continuation_like = doc_type in ("continuation", "medicine_table", "totals", "terms", "signature_footer")

        if not p_inv and is_continuation_like and last_invoice_group is not None:
            g_gstin = last_invoice_group.get("supplier_gstin") or ""
            g_total = last_invoice_group.get("expected_total_pages")
            gstin_compatible = (not p_gstin) or (not g_gstin) or (p_gstin == g_gstin)
            total_compatible = (not p_total) or (not g_total) or (int(p_total) == int(g_total))
            page_not_reset = (p_page is None) or (int(p_page) > 1)
            p_name, g_name = norm_name(identity.get("supplier_name")), norm_name(last_invoice_group.get("supplier_name"))
            p_date, g_date = norm_date(identity.get("invoice_date")), last_invoice_group.get("invoice_date_norm")
            name_compatible = not (p_name and g_name and p_name != g_name and not (p_gstin and g_gstin))
            date_compatible = not (p_date and g_date and p_date != g_date)
            if gstin_compatible and total_compatible and page_not_reset and name_compatible and date_compatible:
                if p_gstin and not g_gstin:
                    last_invoice_group["supplier_gstin"] = p_gstin
                if p_date and not g_date:
                    last_invoice_group["invoice_date_norm"] = p_date
                    last_invoice_group["invoice_date"] = identity["invoice_date"]
                last_invoice_group["photos"].append(photo)
                last_invoice_group["grouping_confidence"] = min(last_invoice_group["grouping_confidence"], 0.72)
                last_invoice_group["grouping_reason"] = (
                    "Grouped continuation/footer page with previous invoice — verify page assignment."
                )
                if not last_invoice_group.get("expected_total_pages") and p_total:
                    try:
                        last_invoice_group["expected_total_pages"] = int(p_total)
                    except (TypeError, ValueError):
                        pass
                continue

        # Rule E: Missing invoice number or new distinct invoice => separate group.
        if not p_inv:
            grp = _new_group(
                photo,
                identity,
                "Missing invoice number — uncertain grouping, operator confirmation required.",
                0.4,
            )
        else:
            grp = _new_group(
                photo,
                identity,
                "Distinct invoice identity detected.",
                0.95 if p_gstin else 0.8,
            )
        last_invoice_group = grp

    if non_invoice_photos:
        groups.append(
            {
                "label": "Non-invoice / attachments",
                "supplier_name": None,
                "supplier_gstin": None,
                "invoice_number": None,
                "invoice_number_norm": None,
                "invoice_date": None,
                "invoice_date_norm": None,
                "buyer_name": None,
                "buyer_gstin": None,
                "order_number": None,
                "irn": None,
                "expected_total_pages": None,
                "grouping_confidence": 0.9,
                "grouping_reason": "Classified as delivery document or unrelated attachment.",
                "is_non_invoice": True,
                "photos": non_invoice_photos,
            }
        )

    # Attach copies to the original group without influencing continuation matching.
    by_id = {p["id"]: grp for grp in groups for p in grp["photos"] if p.get("id")}
    for photo in ordered_photos:
        if photo.get("is_duplicate_of") in by_id:
            by_id[photo["is_duplicate_of"]]["photos"].append(photo)

    # Sort pages inside each group by printed_page_number, breaking ties by first_row_number then upload_order.
    for grp in groups:
        grp["photos"].sort(
            key=lambda p: (
                0 if (p.get("identity") or {}).get("page_number") is not None else 1,
                int((p.get("identity") or {}).get("page_number") or 9999),
                int((p.get("identity") or {}).get("first_row_number") or 9999),
                p.get("upload_order", 0),
            )
        )
    return groups


def detect_missing_pages(group_pages: list[dict[str, Any]], expected_total: int | None) -> list[int]:
    """Return sorted list of missing 1-based printed page numbers, if expected total is known."""
    seen: set[int] = set()
    inferred_total = expected_total
    for p in group_pages:
        if p.get("role") in ("non_invoice", "attachment") or p.get("is_duplicate_of"):
            continue
        pnum = p.get("printed_page_number") or (p.get("identity") or {}).get("page_number")
        ptot = p.get("printed_total_pages") or (p.get("identity") or {}).get("total_pages")
        if pnum is not None:
            try:
                seen.add(int(pnum))
            except (TypeError, ValueError):
                pass
        if ptot is not None:
            try:
                inferred_total = max(inferred_total or 0, int(ptot))
            except (TypeError, ValueError):
                pass
    if not inferred_total or inferred_total <= 1:
        return []
    # If we have no printed page numbers at all, compare raw count.
    if not seen:
        active_count = sum(1 for p in group_pages if p.get("role", "invoice_page") == "invoice_page" and not p.get("is_duplicate_of"))
        if active_count < inferred_total:
            return list(range(active_count + 1, inferred_total + 1))
        return []
    return [n for n in range(1, inferred_total + 1) if n not in seen]

