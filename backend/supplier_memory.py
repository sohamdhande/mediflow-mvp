"""Automatic supplier recognition, remembered item-code application, and approval-time learning."""
from __future__ import annotations

import re
from typing import Any

from backend.critical_fields import validate_gstin_checksum
from backend.grouping import norm_gstin

_SUFFIX_RE = re.compile(
    r"\b(?:private|pvt|limited|ltd|llp|inc|corp|corporation|company|co|pharmaceuticals?|pharma|laboratories|labs?)\b",
    re.IGNORECASE,
)


def normalize_supplier_name(name: str | None) -> str:
    text = _SUFFIX_RE.sub(" ", str(name or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def find_supplier_suggestion(
    conn: Any, supplier_gstin: str | None, supplier_name: str | None
) -> dict[str, Any] | None:
    """Return an exact GSTIN match or (only when GSTIN is missing/invalid) a unique name suggestion."""
    clean_gstin = norm_gstin(supplier_gstin)
    if clean_gstin:
        row = conn.execute("SELECT * FROM suppliers WHERE gstin = ?", (clean_gstin,)).fetchone()
        if row:
            return {"match_type": "gstin", "supplier": dict(row)}
        if validate_gstin_checksum(clean_gstin)[0]:
            return None
    norm_name = normalize_supplier_name(supplier_name)
    if len(norm_name) < 3:
        return None
    hits = [
        dict(r)
        for r in conn.execute("SELECT id, name, gstin FROM suppliers").fetchall()
        if normalize_supplier_name(r["name"]) == norm_name
    ]
    if len(hits) == 1:
        return {"match_type": "name_suggestion", "supplier": hits[0]}
    return None


def get_supplier_memory_summary(conn: Any, group: dict[str, Any]) -> dict[str, Any]:
    from backend import db

    header = group.get("header") or {}
    gstin = norm_gstin(header.get("supplier_gstin"))
    supplier = None
    if group.get("supplier_id"):
        row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (group["supplier_id"],)).fetchone()
        if row:
            supplier = dict(row)
    if supplier:
        sgstin = norm_gstin(supplier.get("gstin")) or gstin
        layout_count = (
            conn.execute("SELECT COUNT(*) FROM invoice_layouts WHERE gstin = ?", (sgstin,)).fetchone()[0]
            if sgstin
            else 0
        )
        codes = db.json_loads(supplier.get("product_code_map_json"), {})
        tpl_name = None
        if supplier.get("default_template_id"):
            trow = conn.execute(
                "SELECT name FROM csv_templates WHERE id = ?", (supplier["default_template_id"],)
            ).fetchone()
            tpl_name = trow["name"] if trow else None
        return {
            "status": "known",
            "supplier_id": supplier["id"],
            "supplier_name": supplier["name"],
            "saved_layouts_count": layout_count,
            "saved_codes_count": len(codes) if isinstance(codes, dict) else 0,
            "default_template_name": tpl_name,
            "suggestion": None,
        }
    match = find_supplier_suggestion(conn, gstin, header.get("supplier_name"))
    if match and match["match_type"] == "name_suggestion":
        s = match["supplier"]
        return {
            "status": "suggested",
            "supplier_id": None,
            "supplier_name": None,
            "saved_layouts_count": 0,
            "saved_codes_count": 0,
            "default_template_name": None,
            "suggestion": {"supplier_id": s["id"], "name": s["name"], "gstin": s.get("gstin")},
        }
    if gstin and validate_gstin_checksum(gstin)[0]:
        return {
            "status": "new",
            "supplier_id": None,
            "supplier_name": header.get("supplier_name"),
            "saved_layouts_count": 0,
            "saved_codes_count": 0,
            "default_template_name": None,
            "suggestion": None,
        }
    return {
        "status": "unknown",
        "supplier_id": None,
        "supplier_name": None,
        "saved_layouts_count": 0,
        "saved_codes_count": 0,
        "default_template_name": None,
        "suggestion": None,
    }


def apply_remembered_item_codes(conn: Any, supplier: dict[str, Any] | None, group_id: str) -> int:
    """Fill blank material_code values strictly from the matched supplier's saved product_code_map."""
    from backend import db

    if not supplier:
        return 0
    raw_map = (
        supplier.get("product_code_map")
        if isinstance(supplier.get("product_code_map"), dict)
        else db.json_loads(supplier.get("product_code_map_json"), {})
    )
    if not isinstance(raw_map, dict) or not raw_map:
        return 0
    code_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_map.items() if str(k).strip() and str(v).strip()}
    if not code_map:
        return 0
    filled = 0
    now = db.utc_now()
    rows = conn.execute(
        "SELECT id, item_name, material_code, hsn_code, row_warnings_json, manually_edited FROM medicine_items WHERE group_id = ?",
        (group_id,),
    ).fetchall()
    for row in rows:
        if row["manually_edited"] or str(row["material_code"] or "").strip():
            continue
        key = str(row["item_name"] or "").strip().lower()
        code = code_map.get(key)
        if not code or (row["hsn_code"] and code == str(row["hsn_code"]).strip()):
            continue
        warnings = db.json_loads(row["row_warnings_json"], [])
        if not isinstance(warnings, list):
            warnings = []
        note = "Item code filled from saved supplier memory."
        if note not in warnings:
            warnings.append(note)
        conn.execute(
            "UPDATE medicine_items SET material_code = ?, row_warnings_json = ?, updated_at = ? WHERE id = ?",
            (code, db.json_dumps(warnings), now, row["id"]),
        )
        filled += 1
    return filled


def save_approved_layouts(conn: Any, group_id: str, username: str) -> int:
    """Save clean, unambiguous page column layouts keyed by (supplier GSTIN, fingerprint)."""
    from backend import column_mapper as mapper
    from backend import db

    header = conn.execute("SELECT supplier_gstin FROM invoice_headers WHERE group_id = ?", (group_id,)).fetchone()
    if not header:
        return 0
    gstin = norm_gstin(header["supplier_gstin"])
    if not gstin or not validate_gstin_checksum(gstin)[0]:
        return 0
    now = db.utc_now()
    layouts_saved = 0
    pages = conn.execute(
        """SELECT p.identity_json, p.id FROM invoice_pages ip
           JOIN uploaded_photos p ON p.id = ip.photo_id
           WHERE ip.group_id = ? AND ip.role = 'invoice_page' AND p.is_duplicate_of IS NULL""",
        (group_id,),
    ).fetchall()
    for p in pages:
        ident = db.json_loads(p["identity_json"], {})
        layout = ident.get("layout") if isinstance(ident, dict) else None
        if not layout or not layout.get("titles") or not layout.get("keys") or not layout.get("fingerprint"):
            continue
        keys = layout["keys"]
        if mapper.ambiguous(keys) or any(k not in mapper.CHOICES for k in keys) or "item_name" not in keys:
            continue
        if norm_gstin(ident.get("supplier_gstin")) and norm_gstin(ident.get("supplier_gstin")) != gstin:
            continue
        conn.execute(
            """INSERT OR REPLACE INTO invoice_layouts (gstin, fingerprint, titles, mapping, confirmed_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (gstin, layout["fingerprint"], db.json_dumps(layout["titles"]), db.json_dumps(keys), username, now),
        )
        layouts_saved += 1
    return layouts_saved


def learn_from_approval(conn: Any, group_id: str, username: str) -> dict[str, Any]:
    """Persist confirmed supplier setup (profile, default template, column layouts, edited item codes)."""
    from backend import db

    group = conn.execute("SELECT * FROM invoice_groups WHERE id = ?", (group_id,)).fetchone()
    header = conn.execute("SELECT * FROM invoice_headers WHERE group_id = ?", (group_id,)).fetchone()
    if not group or not header:
        return {"learned": False, "reason": "Invoice not found."}
    gstin = norm_gstin(header["supplier_gstin"])
    if not gstin or not validate_gstin_checksum(gstin)[0]:
        return {"learned": False, "reason": "A valid 15-character supplier GSTIN is required to remember settings."}

    now = db.utc_now()
    name = (header["supplier_name"] or "").strip() or gstin
    existing = conn.execute("SELECT * FROM suppliers WHERE gstin = ?", (gstin,)).fetchone()
    is_new = existing is None
    tpl_id = group["template_id"]
    if existing:
        sid = existing["id"]
        code_map = db.json_loads(existing["product_code_map_json"], {})
        if not isinstance(code_map, dict):
            code_map = {}
        corrections = db.json_loads(existing["corrections_json"], [])
        if not isinstance(corrections, list):
            corrections = []
    else:
        sid = db.new_id("sup")
        code_map = {}
        corrections = []

    # Learn manually edited material_code values only (never batch/expiry/mrp/qty/rates/HSN).
    codes_learned = 0
    for row in conn.execute(
        "SELECT item_name, material_code, hsn_code FROM medicine_items WHERE group_id = ? AND manually_edited = 1",
        (group_id,),
    ).fetchall():
        iname = str(row["item_name"] or "").strip().lower()
        mcode = str(row["material_code"] or "").strip()
        hsn = str(row["hsn_code"] or "").strip()
        if not iname or not mcode or (hsn and mcode == hsn):
            continue
        if code_map.get(iname) != mcode:
            code_map[iname] = mcode
            codes_learned += 1

    # Auto-save every clean, non-ambiguous page column layout matching this GSTIN.
    layouts_saved = save_approved_layouts(conn, group_id, username)

    tpl_name = None
    if tpl_id:
        trow = conn.execute("SELECT name FROM csv_templates WHERE id = ?", (tpl_id,)).fetchone()
        tpl_name = trow["name"] if trow else None

    corrections.append({
        "group_id": group_id,
        "invoice_number": header["invoice_number"],
        "learned_at": now,
        "learned_by": username,
        "layouts_saved": layouts_saved,
        "codes_learned": codes_learned,
        "template_name": tpl_name,
    })
    corrections = corrections[-50:]

    if is_new:
        conn.execute(
            """INSERT INTO suppliers
               (id, name, gstin, layout_notes, default_date_format, scheme_rules_json, validation_rules_json,
                default_template_id, product_code_map_json, corrections_json, approved_by, created_at, updated_at)
               VALUES (?, ?, ?, NULL, NULL, '{}', '{}', ?, ?, ?, ?, ?, ?)""",
            (sid, name, gstin, tpl_id, db.json_dumps(code_map), db.json_dumps(corrections), username, now, now),
        )
    else:
        conn.execute(
            """UPDATE suppliers
               SET default_template_id = COALESCE(?, default_template_id),
                   product_code_map_json = ?,
                   corrections_json = ?,
                   approved_by = ?,
                   updated_at = ?
               WHERE id = ?""",
            (tpl_id, db.json_dumps(code_map), db.json_dumps(corrections), username, now, sid),
        )

    conn.execute("UPDATE invoice_groups SET supplier_id = ? WHERE id = ?", (sid, group_id))
    return {
        "learned": True,
        "supplier_id": sid,
        "supplier_name": name if is_new else existing["name"],
        "is_new_supplier": is_new,
        "layouts_saved": layouts_saved,
        "codes_learned": codes_learned,
        "saved_template_name": tpl_name,
    }

