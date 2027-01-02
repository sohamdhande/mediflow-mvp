"""Data-only snapshot export & idempotent merge-restore for client-side phone vault storage."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from backend import db
from backend.review_policy import CORRECTION_REQUIRED

SCHEMA_VERSION = 1
MAX_SYNC_BYTES = 16 * 1024 * 1024
MAX_FUTURE_SKEW = timedelta(minutes=5)
ALLOWED_SESSION_STATUSES = {"uploaded", "grouped", "processing", "partial", "completed", "cancelled", "failed", "classifying"}
ALLOWED_GROUP_STATUSES = {"pending", "processing", "review", "verified", "error", "approved", "exported", "cancelled"}
ALLOWED_ROW_STATUSES = {"verified", "review", "error"}
ALLOWED_ISSUE_SEVERITIES = {"error", "review", "info"}
ALLOWED_ISSUE_CATEGORIES = {"invoice", "medicine", "financial", "quantity", "completeness", "duplicate"}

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


def _parse_iso_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _valid_json_text(value: Any, expected_type: type, fallback: str) -> str:
    if isinstance(value, expected_type):
        return json.dumps(value, ensure_ascii=False)
    if not isinstance(value, str) or not value.strip():
        return fallback
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return fallback
    return json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, expected_type) else fallback


def _safe_ts_for_write(value: Any, now_dt: datetime, now_iso: str) -> tuple[datetime, str]:
    parsed = _parse_iso_ts(value)
    if parsed is None or parsed > now_dt + MAX_FUTURE_SKEW:
        return now_dt, now_iso
    return parsed, parsed.isoformat(timespec="microseconds")


def _upsert_by_updated_at(
    conn: sqlite3.Connection,
    table: str,
    pk_cols: tuple[str, ...],
    cols: tuple[str, ...],
    data: dict[str, Any],
    *,
    now_dt: datetime | None = None,
) -> bool:
    now_dt = now_dt or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="microseconds")
    raw_incoming = _parse_iso_ts(data.get("updated_at"))
    incoming_dt, incoming_iso = _safe_ts_for_write(data.get("updated_at"), now_dt, now_iso)
    data = {**data, "updated_at": incoming_iso}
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
    current_dt = _parse_iso_ts(existing["updated_at"])
    # Reject unparseable/future updates and compare timezone-aware UTC datetimes.
    if raw_incoming is None or raw_incoming > now_dt + MAX_FUTURE_SKEW:
        return False
    if current_dt is None or incoming_dt > current_dt:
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
    """Merge a data-only snapshot idempotently by PK and timezone-aware updated_at.

    Only admins may restore shared tables (suppliers, templates, layouts).
    Operators may restore only their own scan data; approval claims are revalidated.
    """
    from backend import pipeline

    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported backup format.")
    is_admin = user.get("role") == "admin"
    username = user["username"]
    owner = None if is_admin else username
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="microseconds")
    restored = {k: 0 for k in ("suppliers", "templates", "layouts", "sessions", "groups", "items")}
    skipped_shared = 0

    with db.get_conn(write=True) as conn:
        vid = _vault_id(conn)
        supplier_id_map: dict[str, str] = {}
        if is_admin:
            for raw in payload.get("suppliers") or []:
                row = _pick(raw, SUPPLIER_COLS)
                if not row or not row["id"] or not str(row["name"] or "").strip():
                    continue
                gstin = row["gstin"]
                if gstin:
                    conflict = conn.execute(
                        "SELECT id, updated_at FROM suppliers WHERE gstin=? AND id!=?", (gstin, row["id"])
                    ).fetchone()
                    if conflict:
                        supplier_id_map[row["id"]] = conflict["id"]
                        continue
                row["scheme_rules_json"] = _valid_json_text(row["scheme_rules_json"], dict, "{}")
                row["validation_rules_json"] = _valid_json_text(row["validation_rules_json"], dict, "{}")
                row["product_code_map_json"] = _valid_json_text(row["product_code_map_json"], dict, "{}")
                row["corrections_json"] = _valid_json_text(row["corrections_json"], list, "[]")
                row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
                if _upsert_by_updated_at(conn, "suppliers", ("id",), SUPPLIER_COLS, row, now_dt=now_dt):
                    restored["suppliers"] += 1
                supplier_id_map[row["id"]] = row["id"]
        else:
            skipped_shared += len(payload.get("suppliers") or [])

        known_suppliers = {r[0] for r in conn.execute("SELECT id FROM suppliers")}
        if is_admin:
            for raw in payload.get("templates") or []:
                row = _pick(raw, TEMPLATE_COLS)
                if not row or not row["id"] or not str(row["name"] or "").strip():
                    continue
                headers_json = _valid_json_text(row["headers_json"], list, "")
                mapping_json = _valid_json_text(row["mapping_json"], dict, "")
                if not headers_json or not mapping_json:
                    continue
                row["headers_json"] = headers_json
                row["sample_row_json"] = _valid_json_text(row["sample_row_json"], list, "[]")
                row["mapping_json"] = mapping_json
                row["format_options_json"] = (
                    _valid_json_text(row["format_options_json"], dict, "{}")
                    if row["format_options_json"] is not None else None
                )
                mapped_sup = supplier_id_map.get(row["supplier_id"] or "")
                row["supplier_id"] = mapped_sup if mapped_sup in known_suppliers else None
                row["encoding"] = row["encoding"] if row["encoding"] in ("utf-8-sig", "utf-8", "cp1252") else "utf-8-sig"
                row["is_default"] = 1 if row["is_default"] else 0
                row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
                changed = _upsert_by_updated_at(conn, "csv_templates", ("id",), TEMPLATE_COLS, row, now_dt=now_dt)
                if changed:
                    restored["templates"] += 1
                    if row["is_default"]:
                        conn.execute("UPDATE csv_templates SET is_default = 0 WHERE id != ?", (row["id"],))
        else:
            skipped_shared += len(payload.get("templates") or [])

        known_templates = {r[0] for r in conn.execute("SELECT id FROM csv_templates")}
        if is_admin:
            for sup_row in conn.execute("SELECT id, default_template_id FROM suppliers WHERE default_template_id IS NOT NULL").fetchall():
                if sup_row["default_template_id"] not in known_templates:
                    conn.execute("UPDATE suppliers SET default_template_id = NULL WHERE id = ?", (sup_row["id"],))
            for raw in payload.get("layouts") or []:
                row = _pick(raw, LAYOUT_COLS)
                if not row or not row["gstin"] or not row["fingerprint"]:
                    continue
                titles_json = _valid_json_text(row["titles"], list, "")
                mapping_json = _valid_json_text(row["mapping"], list, "")
                if not titles_json or not mapping_json:
                    continue
                row["titles"] = titles_json
                row["mapping"] = mapping_json
                row["confirmed_by"] = row["confirmed_by"] or username
                if _upsert_by_updated_at(conn, "invoice_layouts", ("gstin", "fingerprint"), LAYOUT_COLS, row, now_dt=now_dt):
                    restored["layouts"] += 1
        else:
            skipped_shared += len(payload.get("layouts") or [])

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
            row["created_by"] = row["created_by"] if is_admin and row["created_by"] else username
            row["status"] = row["status"] if row["status"] in ALLOWED_SESSION_STATUSES else "completed"
            row["photo_count"] = max(0, int(row["photo_count"] or 0))
            if row["idempotency_key"]:
                clash = conn.execute(
                    "SELECT 1 FROM scan_sessions WHERE idempotency_key=? AND id!=?",
                    (row["idempotency_key"], row["id"]),
                ).fetchone()
                if clash:
                    row["idempotency_key"] = None
            row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
            allowed_sessions.add(row["id"])
            if _upsert_by_updated_at(conn, "scan_sessions", ("id",), SESSION_COLS, row, now_dt=now_dt):
                restored["sessions"] += 1

        allowed_groups: set[str] = set()
        claimed_approved_groups: set[str] = set()
        for raw in payload.get("groups") or []:
            row = _pick(raw, GROUP_COLS)
            if not row or not row["id"] or row["session_id"] not in allowed_sessions:
                continue
            mapped_sup = supplier_id_map.get(row["supplier_id"] or "") if is_admin else (row["supplier_id"] if row["supplier_id"] in known_suppliers else None)
            row["supplier_id"] = mapped_sup if mapped_sup in known_suppliers else None
            row["template_id"] = row["template_id"] if row["template_id"] in known_templates else None
            row["label"] = row["label"] or "Restored invoice"
            row["missing_pages_json"] = _valid_json_text(row["missing_pages_json"], list, "[]")
            status = row["status"] if row["status"] in ALLOWED_GROUP_STATUSES else "review"
            existing_grp = conn.execute("SELECT session_id, status FROM invoice_groups WHERE id=?", (row["id"],)).fetchone()
            if existing_grp and existing_grp["session_id"] not in allowed_sessions:
                continue
            if status in ("approved", "exported"):
                if not is_admin and existing_grp and existing_grp["status"] not in ("approved", "exported"):
                    # Operators cannot promote an existing unapproved bill via restore.
                    status = existing_grp["status"]
                else:
                    claimed_approved_groups.add(row["id"])
            row["status"] = status
            row["is_non_invoice"] = 1 if row["is_non_invoice"] else 0
            row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
            allowed_groups.add(row["id"])
            if _upsert_by_updated_at(conn, "invoice_groups", ("id",), GROUP_COLS, row, now_dt=now_dt):
                restored["groups"] += 1

        for raw in payload.get("headers") or []:
            row = _pick(raw, HEADER_COLS)
            if not row or row["group_id"] not in allowed_groups:
                continue
            cols = (*HEADER_COLS, "invoice_key")
            row["confidence_json"] = _valid_json_text(row["confidence_json"], dict, "{}")
            row["source_pages_json"] = _valid_json_text(row["source_pages_json"], list, "[]")
            row["invoice_key"] = db.invoice_key(row["supplier_gstin"], row["invoice_number"])
            _upsert_by_updated_at(conn, "invoice_headers", ("group_id",), cols, row, now_dt=now_dt)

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
            row["item_order"] = max(0, int(row["item_order"] or 0))
            row["confidence_json"] = _valid_json_text(row["confidence_json"], dict, "{}")
            row["row_warnings_json"] = _valid_json_text(row["row_warnings_json"], list, "[]")
            row["row_status"] = row["row_status"] if row["row_status"] in ALLOWED_ROW_STATUSES else "review"
            row["is_duplicate_flag"] = 1 if row["is_duplicate_flag"] else 0
            row["manually_edited"] = 1 if row["manually_edited"] else 0
            existing_item = conn.execute("SELECT group_id FROM medicine_items WHERE id=?", (row["id"],)).fetchone()
            if existing_item and existing_item["group_id"] not in allowed_groups:
                continue
            if _upsert_by_updated_at(conn, "medicine_items", ("id",), ITEM_COLS, row, now_dt=now_dt):
                restored["items"] += 1

        if allowed_groups:
            ag_ph = ",".join("?" for _ in allowed_groups)
            known_items = {
                r[0] for r in conn.execute(
                    f"SELECT id FROM medicine_items WHERE group_id IN ({ag_ph})",
                    tuple(allowed_groups),
                )
            }
        else:
            known_items = set()
        for item_id, dup_id in dup_links:
            if item_id in known_items and dup_id in known_items:
                conn.execute("UPDATE medicine_items SET duplicate_of_item_id=? WHERE id=?", (dup_id, item_id))

        for raw in payload.get("issues") or []:
            row = _pick(raw, ISSUE_COLS)
            if not row or not row["id"] or row["group_id"] not in allowed_groups or not row["code"] or not row["message"]:
                continue
            row["item_id"] = row["item_id"] if row["item_id"] in known_items else None
            # Blocking codes can never be restored as acknowledged.
            if row["code"] in CORRECTION_REQUIRED:
                row["acknowledged"] = 0
                row["acknowledged_by"] = None
                row["acknowledged_at"] = None
            else:
                row["acknowledged"] = 1 if row["acknowledged"] else 0
                if row["acknowledged"] and not is_admin:
                    row["acknowledged_by"] = username
            row["severity"] = row["severity"] if row["severity"] in ALLOWED_ISSUE_SEVERITIES else "review"
            row["category"] = row["category"] if row["category"] in ALLOWED_ISSUE_CATEGORIES else "invoice"
            row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
            placeholders = ",".join("?" for _ in ISSUE_COLS)
            conn.execute(
                f"INSERT OR IGNORE INTO validation_issues ({','.join(ISSUE_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in ISSUE_COLS),
            )

        inserted_approval_ids: dict[str, list[str]] = {}
        for raw in payload.get("approvals") or []:
            row = _pick(raw, APPROVAL_COLS)
            if not row or not row["id"] or row["group_id"] not in allowed_groups:
                continue
            if not is_admin and row["approved_by"] != username:
                continue
            row["approved_by"] = row["approved_by"] or username
            row["status"] = row["status"] if row["status"] in ("approved", "rejected", "reopened") else "approved"
            row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
            placeholders = ",".join("?" for _ in APPROVAL_COLS)
            res = conn.execute(
                f"INSERT OR IGNORE INTO approval_records ({','.join(APPROVAL_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in APPROVAL_COLS),
            )
            if res.rowcount:
                inserted_approval_ids.setdefault(row["group_id"], []).append(row["id"])

        for raw in payload.get("row_checks") or []:
            row = _pick(raw, ROW_CHECK_COLS)
            if not row or row["group_id"] not in allowed_groups or row["item_id"] not in known_items:
                continue
            row["result_json"] = _valid_json_text(row["result_json"], dict, "{}")
            row["created_at"] = _safe_ts_for_write(row["created_at"], now_dt, now)[1]
            placeholders = ",".join("?" for _ in ROW_CHECK_COLS)
            conn.execute(
                f"INSERT OR IGNORE INTO row_checks ({','.join(ROW_CHECK_COLS)}) VALUES ({placeholders})",
                tuple(row[c] for c in ROW_CHECK_COLS),
            )

        # Revalidate any group claiming approved/exported status; downgrade if invalid.
        for gid in claimed_approved_groups:
            cur_status = conn.execute("SELECT status FROM invoice_groups WHERE id=?", (gid,)).fetchone()["status"]
            if cur_status not in ("approved", "exported"):
                continue
            pipeline._validate_in_conn(conn, gid)
            has_items = conn.execute("SELECT 1 FROM medicine_items WHERE group_id=?", (gid,)).fetchone()
            open_issues = conn.execute(
                "SELECT COUNT(*) FROM validation_issues WHERE group_id=? AND acknowledged=0", (gid,)
            ).fetchone()[0]
            if has_items and open_issues == 0:
                conn.execute("UPDATE invoice_groups SET status=? WHERE id=?", (cur_status, gid))
            else:
                for apr_id in inserted_approval_ids.get(gid, []):
                    conn.execute("DELETE FROM approval_records WHERE id=?", (apr_id,))

        return {"vault_id": vid, "restored": restored, "skipped_shared": skipped_shared, "counts": _counts(conn, owner)}
