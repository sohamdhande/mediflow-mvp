"""Data-only snapshot export & idempotent merge-restore for client-side phone vault storage."""
from __future__ import annotations

import sqlite3
from typing import Any

from backend import db

SCHEMA_VERSION = 1
MAX_SYNC_BYTES = 16 * 1024 * 1024

SUPPLIER_COLS = (
    "id", "name", "gstin", "layout_notes", "default_date_format",
    "scheme_rules_json", "validation_rules_json", "default_template_id",
    "product_code_map_json", "corrections_json", "approved_by",
    "created_at", "updated_at",
)
TEMPLATE_COLS = (
    "id", "name", "supplier_id", "source_filename", "headers_json",
    "sample_row_json", "mapping_json", "date_format", "encoding",
    "format_options_json", "is_default", "created_at", "updated_at",
)
LAYOUT_COLS = ("gstin", "fingerprint", "titles", "mapping", "confirmed_by", "updated_at")
SESSION_COLS = (
    "id", "created_by", "status", "title", "idempotency_key",
    "photo_count", "created_at", "updated_at",
)
GROUP_COLS = (
    "id", "session_id", "label", "status", "grouping_confidence",
    "grouping_reason", "supplier_id", "template_id", "is_non_invoice",
    "expected_total_pages", "missing_pages_json", "duplicate_invoice_warning",
    "created_at", "updated_at",
)
HEADER_COLS = (
    "group_id", "supplier_name", "supplier_gstin", "invoice_number", "invoice_date",
    "due_date", "buyer_name", "buyer_gstin", "buyer_code", "place_of_supply",
    "order_number", "irn", "taxable_total", "cgst_total", "sgst_total",
    "igst_total", "round_off", "invoice_total", "confidence_json",
    "source_pages_json", "invoice_number_raw", "invoice_number_normalized",
    "supplier_gstin_raw", "buyer_gstin_raw", "updated_at",
)
ITEM_COLS = (
    "id", "group_id", "batch_id", "source_photo_id", "source_page",
    "row_number", "item_order", "material_code", "item_name", "hsn_code",
    "pack", "manufacturer_name", "batch_number", "manufacturing_date",
    "expiry_date", "invoice_quantity", "paid_quantity", "bonus_quantity",
    "purchase_rate", "billing_rate", "ptr", "pts", "mrp", "discount_percent",
    "discount_amount", "taxable_value", "cgst_rate", "cgst_amount",
    "sgst_rate", "sgst_amount", "igst_rate", "igst_amount", "net_amount",
    "confidence_json", "row_warnings_json", "row_status", "is_duplicate_flag",
    "duplicate_of_item_id", "manually_edited", "updated_at",
)
ISSUE_COLS = (
    "id", "group_id", "item_id", "code", "severity", "category", "field",
    "message", "acknowledged", "acknowledged_by", "acknowledged_at", "created_at",
)
APPROVAL_COLS = ("id", "group_id", "approved_by", "status", "notes", "created_at")
ROW_CHECK_COLS = ("group_id", "item_id", "result_json", "created_at")


def _vault_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM server_meta WHERE key='vault_id'").fetchone()
    if row:
        return row["value"]
    vid = db.new_id("vlt")
    conn.execute("INSERT OR IGNORE INTO server_meta (key, value) VALUES ('vault_id', ?)", (vid,))
    return conn.execute("SELECT value FROM server_meta WHERE key='vault_id'").fetchone()["value"]


def _counts(conn: sqlite3.Connection, owner: str | None) -> dict[str, int]:
    sessions = conn.execute(
        "SELECT COUNT(*) FROM scan_sessions WHERE (? IS NULL OR created_by=?)", (owner, owner)
    ).fetchone()[0]
    groups = conn.execute(
        """SELECT COUNT(*) FROM invoice_groups g JOIN scan_sessions s ON s.id=g.session_id
           WHERE (? IS NULL OR s.created_by=?)""",
        (owner, owner),
    ).fetchone()[0]
    items = conn.execute(
        """SELECT COUNT(*) FROM medicine_items m JOIN invoice_groups g ON g.id=m.group_id
           JOIN scan_sessions s ON s.id=g.session_id WHERE (? IS NULL OR s.created_by=?)""",
        (owner, owner),
    ).fetchone()[0]
    return {
        "suppliers": conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0],
        "templates": conn.execute("SELECT COUNT(*) FROM csv_templates").fetchone()[0],
        "layouts": conn.execute("SELECT COUNT(*) FROM invoice_layouts").fetchone()[0],
        "sessions": sessions,
        "groups": groups,
        "items": items,
    }


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _pick(row: Any, cols: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    return {col: row.get(col) for col in cols}


def _upsert_by_updated_at(
    conn: sqlite3.Connection,
    table: str,
    pk_cols: tuple[str, ...],
    cols: tuple[str, ...],
    data: dict[str, Any],
) -> bool:
    where = " AND ".join(f"{c}=?" for c in pk_cols)
    existing = conn.execute(
        f"SELECT updated_at FROM {table} WHERE {where}", tuple(data[c] for c in pk_cols)
    ).fetchone()
    if not existing:
        placeholders = ",".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
            tuple(data[c] for c in cols),
        )
        return True
    incoming_ts = str(data.get("updated_at") or "")
    current_ts = str(existing["updated_at"] or "")
    if incoming_ts > current_ts:
        set_cols = [c for c in cols if c not in pk_cols]
        assignments = ",".join(f"{c}=?" for c in set_cols)
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE {where}",
            tuple(data[c] for c in set_cols) + tuple(data[c] for c in pk_cols),
        )
        return True
    return False


def get_status(user: dict[str, str]) -> dict[str, Any]:
    owner = None if user.get("role") == "admin" else user["username"]
    with db.get_conn() as conn:
        vid = _vault_id(conn)
        return {"schema_version": SCHEMA_VERSION, "vault_id": vid, "counts": _counts(conn, owner)}


def export_snapshot(user: dict[str, str]) -> dict[str, Any]:
    """Return all user-accessible structured data (no photos, OCR blobs, or auth state)."""
    owner = None if user.get("role") == "admin" else user["username"]
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        vid = _vault_id(conn)
        sessions = _rows(
            conn,
            f"SELECT {','.join(SESSION_COLS)} FROM scan_sessions WHERE (? IS NULL OR created_by=?) ORDER BY created_at ASC",
            (owner, owner),
        )
        sids = [s["id"] for s in sessions]
        groups: list[dict[str, Any]] = []
        headers: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        approvals: list[dict[str, Any]] = []
        row_checks: list[dict[str, Any]] = []
        if sids:
            s_ph = ",".join("?" for _ in sids)
            groups = _rows(
                conn,
                f"SELECT {','.join(GROUP_COLS)} FROM invoice_groups WHERE session_id IN ({s_ph})",
                tuple(sids),
            )
            gids = [g["id"] for g in groups]
            if gids:
                g_ph = ",".join("?" for _ in gids)
                headers = _rows(
                    conn,
                    f"SELECT {','.join(HEADER_COLS)} FROM invoice_headers WHERE group_id IN ({g_ph})",
                    tuple(gids),
                )
                items = _rows(
                    conn,
                    f"""SELECT {','.join(ITEM_COLS)} FROM medicine_items
                        WHERE group_id IN ({g_ph}) ORDER BY item_order ASC, row_number ASC""",
                    tuple(gids),
                )
                for it in items:
                    it["batch_id"] = None
                    it["source_photo_id"] = None
                issues = _rows(
                    conn,
                    f"SELECT {','.join(ISSUE_COLS)} FROM validation_issues WHERE group_id IN ({g_ph})",
                    tuple(gids),
                )
                approvals = _rows(
                    conn,
                    f"SELECT {','.join(APPROVAL_COLS)} FROM approval_records WHERE group_id IN ({g_ph})",
                    tuple(gids),
                )
                row_checks = _rows(
                    conn,
                    f"SELECT {','.join(ROW_CHECK_COLS)} FROM row_checks WHERE group_id IN ({g_ph})",
                    tuple(gids),
                )
        return {
            "schema_version": SCHEMA_VERSION,
            "vault_id": vid,
            "exported_at": db.utc_now(),
            "suppliers": _rows(conn, f"SELECT {','.join(SUPPLIER_COLS)} FROM suppliers"),
            "templates": _rows(conn, f"SELECT {','.join(TEMPLATE_COLS)} FROM csv_templates"),
            "layouts": _rows(conn, f"SELECT {','.join(LAYOUT_COLS)} FROM invoice_layouts"),
            "sessions": sessions,
            "groups": groups,
            "headers": headers,
            "items": items,
            "issues": issues,
            "approvals": approvals,
            "row_checks": row_checks,
        }


def restore_snapshot(payload: dict[str, Any], user: dict[str, str]) -> dict[str, Any]:
    """Merge a data-only snapshot idempotently by PK and updated_at."""
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported backup format.")
    is_admin = user.get("role") == "admin"
    username = user["username"]
    owner = None if is_admin else username
    restored = {k: 0 for k in ("suppliers", "templates", "layouts", "sessions", "groups", "items")}

    with db.get_conn(write=True) as conn:
        vid = _vault_id(conn)
        supplier_id_map: dict[str, str] = {}
        for raw in payload.get("suppliers") or []:
            row = _pick(raw, SUPPLIER_COLS)
            if not row or not row["id"] or not row["name"]:
                continue
            gstin = row["gstin"]
            if gstin:
                conflict = conn.execute(
                    "SELECT id, updated_at FROM suppliers WHERE gstin=? AND id!=?", (gstin, row["id"])
                ).fetchone()
                if conflict:
                    supplier_id_map[row["id"]] = conflict["id"]
                    continue
            now = db.utc_now()
            row["created_at"] = row["created_at"] or now
            row["updated_at"] = row["updated_at"] or now
            if _upsert_by_updated_at(conn, "suppliers", ("id",), SUPPLIER_COLS, row):
                restored["suppliers"] += 1
            supplier_id_map[row["id"]] = row["id"]

        known_suppliers = {r[0] for r in conn.execute("SELECT id FROM suppliers")}
        for raw in payload.get("templates") or []:
            row = _pick(raw, TEMPLATE_COLS)
            if not row or not row["id"] or not row["name"] or not row["headers_json"] or not row["mapping_json"]:
                continue
            mapped_sup = supplier_id_map.get(row["supplier_id"] or "")
            row["supplier_id"] = mapped_sup if mapped_sup in known_suppliers else None
            row["encoding"] = row["encoding"] or "utf-8-sig"
            row["is_default"] = 1 if row["is_default"] else 0
            now = db.utc_now()
            row["created_at"] = row["created_at"] or now
            row["updated_at"] = row["updated_at"] or now
            if _upsert_by_updated_at(conn, "csv_templates", ("id",), TEMPLATE_COLS, row):
                restored["templates"] += 1

        known_templates = {r[0] for r in conn.execute("SELECT id FROM csv_templates")}
        for raw in payload.get("layouts") or []:
            row = _pick(raw, LAYOUT_COLS)
            if not row or not row["gstin"] or not row["fingerprint"] or not row["titles"] or not row["mapping"]:
                continue
            row["confirmed_by"] = row["confirmed_by"] or username
            row["updated_at"] = row["updated_at"] or db.utc_now()
            if _upsert_by_updated_at(conn, "invoice_layouts", ("gstin", "fingerprint"), LAYOUT_COLS, row):
                restored["layouts"] += 1

        allowed_sessions: set[str] = set()
        for raw in payload.get("sessions") or []:
            row = _pick(raw, SESSION_COLS)
            if not row or not row["id"]:
                continue
            if not is_admin and row["created_by"] != username:
                continue
            existing = conn.execute("SELECT created_by FROM scan_sessions WHERE id=?", (row["id"],)).fetchone()
            if existing and not is_admin and existing["created_by"] != username:
                continue
            row["created_by"] = row["created_by"] or username
            row["status"] = row["status"] or "completed"
            row["photo_count"] = int(row["photo_count"] or 0)
            if row["idempotency_key"]:
                clash = conn.execute(
                    "SELECT 1 FROM scan_sessions WHERE idempotency_key=? AND id!=?",
                    (row["idempotency_key"], row["id"]),
                ).fetchone()
                if clash:
                    row["idempotency_key"] = None
            now = db.utc_now()
            row["created_at"] = row["created_at"] or now
            row["updated_at"] = row["updated_at"] or now
            allowed_sessions.add(row["id"])
            if _upsert_by_updated_at(conn, "scan_sessions", ("id",), SESSION_COLS, row):
                restored["sessions"] += 1

        allowed_groups: set[str] = set()
        for raw in payload.get("groups") or []:
            row = _pick(raw, GROUP_COLS)
            if not row or not row["id"] or row["session_id"] not in allowed_sessions:
                continue
            mapped_sup = supplier_id_map.get(row["supplier_id"] or "")
            row["supplier_id"] = mapped_sup if mapped_sup in known_suppliers else None
            row["template_id"] = row["template_id"] if row["template_id"] in known_templates else None
            row["label"] = row["label"] or "Restored invoice"
            row["status"] = row["status"] or "review"
            row["is_non_invoice"] = 1 if row["is_non_invoice"] else 0
            existing_grp = conn.execute("SELECT session_id FROM invoice_groups WHERE id=?", (row["id"],)).fetchone()
            if existing_grp and existing_grp["session_id"] not in allowed_sessions:
                continue
            now = db.utc_now()
            row["created_at"] = row["created_at"] or now
            row["updated_at"] = row["updated_at"] or now
            allowed_groups.add(row["id"])
            if _upsert_by_updated_at(conn, "invoice_groups", ("id",), GROUP_COLS, row):
                restored["groups"] += 1

        for raw in payload.get("headers") or []:
            row = _pick(raw, HEADER_COLS)
            if not row or row["group_id"] not in allowed_groups:
                continue
            cols = (*HEADER_COLS, "invoice_key")
            row["updated_at"] = row["updated_at"] or db.utc_now()
            row["invoice_key"] = db.invoice_key(row["supplier_gstin"], row["invoice_number"])
            _upsert_by_updated_at(conn, "invoice_headers", ("group_id",), cols, row)

        dup_links: list[tuple[str, str]] = []
        for raw in payload.get("items") or []:
            row = _pick(raw, ITEM_COLS)
            if not row or not row["id"] or row["group_id"] not in allowed_groups:
                continue
            if row["duplicate_of_item_id"]:
                dup_links.append((row["id"], row["duplicate_of_item_id"]))
            row["batch_id"] = None
            row["source_photo_id"] = None
            row["duplicate_of_item_id"] = None
            row["item_order"] = int(row["item_order"] or 0)
            row["row_status"] = row["row_status"] or "review"
            row["is_duplicate_flag"] = 1 if row["is_duplicate_flag"] else 0
            row["manually_edited"] = 1 if row["manually_edited"] else 0
            existing_item = conn.execute("SELECT group_id FROM medicine_items WHERE id=?", (row["id"],)).fetchone()
            if existing_item and existing_item["group_id"] not in allowed_groups:
                continue
            row["updated_at"] = row["updated_at"] or db.utc_now()
            if _upsert_by_updated_at(conn, "medicine_items", ("id",), ITEM_COLS, row):
                restored["items"] += 1

        known_items = {r[0] for r in conn.execute("SELECT id FROM medicine_items")}
        for item_id, dup_id in dup_links:
            if item_id in known_items and dup_id in known_items:
                conn.execute("UPDATE medicine_items SET duplicate_of_item_id=? WHERE id=?", (dup_id, item_id))

        for raw in payload.get("issues") or []:
            row = _pick(raw, ISSUE_COLS)
            if not row or not row["id"] or row["group_id"] not in allowed_groups or not row["code"] or not row["message"]:
                continue
            row["item_id"] = row["item_id"] if row["item_id"] in known_items else None
            row["acknowledged"] = 1 if row["acknowledged"] else 0
            row["severity"] = row["severity"] or "review"
            row["category"] = row["category"] or "invoice"
            row["created_at"] = row["created_at"] or db.utc_now()
            placeholders = ",".join("?" for _ in ISSUE_COLS)
            conn.execute(
                f"INSERT OR IGNORE INTO validation_issues ({','.join(ISSUE_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in ISSUE_COLS),
            )

        for raw in payload.get("approvals") or []:
            row = _pick(raw, APPROVAL_COLS)
            if not row or not row["id"] or row["group_id"] not in allowed_groups:
                continue
            row["approved_by"] = row["approved_by"] or username
            row["status"] = row["status"] or "approved"
            row["created_at"] = row["created_at"] or db.utc_now()
            placeholders = ",".join("?" for _ in APPROVAL_COLS)
            conn.execute(
                f"INSERT OR IGNORE INTO approval_records ({','.join(APPROVAL_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in APPROVAL_COLS),
            )

        for raw in payload.get("row_checks") or []:
            row = _pick(raw, ROW_CHECK_COLS)
            if not row or row["group_id"] not in allowed_groups or row["item_id"] not in known_items:
                continue
            row["result_json"] = row["result_json"] or "{}"
            row["created_at"] = row["created_at"] or db.utc_now()
            placeholders = ",".join("?" for _ in ROW_CHECK_COLS)
            conn.execute(
                f"INSERT OR IGNORE INTO row_checks ({','.join(ROW_CHECK_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in ROW_CHECK_COLS),
            )

        return {"vault_id": vid, "restored": restored, "counts": _counts(conn, owner)}
