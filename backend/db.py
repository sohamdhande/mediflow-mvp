from __future__ import annotations

import csv
import io
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from backend import config
from backend.review_policy import CORRECTION_REQUIRED
from backend.grouping import norm_gstin, norm_invoice_no


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:16]
    return f"{prefix}_{raw}" if prefix else raw


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def json_loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def get_db_path() -> Path:
    # Re-read env lazily if tests override MEDIFLOW_DB_PATH.
    import os

    override = os.getenv("MEDIFLOW_DB_PATH")
    return Path(override).resolve() if override else config.DB_PATH


class _Connection(sqlite3.Connection):
    """Keep retired crop files until the write that invalidates them commits."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.retired_crops = []
        self.new_crops = []


def _remove_crops(paths):
    for path in paths:
        try:
            if Path(path).parent.resolve() == (config.PHOTOS_DIR / "crops").resolve():
                Path(path).unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def get_conn(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False, factory=_Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        _remove_crops(conn.new_crops)
        raise
    else:
        _remove_crops(conn.retired_crops)
    finally:
        conn.close()


def init_db() -> None:
    config.ensure_data_dirs()
    migration_file = config.MIGRATIONS_DIR / "001_initial.sql"
    with get_conn() as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        if "001_initial" not in applied and migration_file.is_file():
            conn.executescript(migration_file.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("001_initial", utc_now()),
            )
        if "002_invoice_lookup" not in applied:
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM schema_migrations WHERE version='002_invoice_lookup'").fetchone():
                conn.execute("ALTER TABLE invoice_headers ADD COLUMN invoice_key TEXT")
                for row in conn.execute("SELECT group_id, supplier_gstin, invoice_number FROM invoice_headers"):
                    conn.execute("UPDATE invoice_headers SET invoice_key=? WHERE group_id=?",
                                 (invoice_key(row["supplier_gstin"], row["invoice_number"]), row["group_id"]))
                conn.execute("CREATE INDEX idx_invoice_key ON invoice_headers(invoice_key)")
                conn.execute("CREATE INDEX idx_items_batch ON medicine_items(batch_id)")
                conn.execute("CREATE INDEX idx_issues_item ON validation_issues(item_id)")
                conn.execute("CREATE INDEX idx_approvals_group ON approval_records(group_id)")
                conn.execute("CREATE INDEX idx_sessions_created ON scan_sessions(created_at DESC)")
                conn.execute("INSERT INTO schema_migrations VALUES ('002_invoice_lookup', ?)", (utc_now(),))
        # Short-lived single-page responses survive a failed sibling request or restart.
        conn.execute("""CREATE TABLE IF NOT EXISTS pending_page_reads (
            photo_id TEXT PRIMARY KEY REFERENCES uploaded_photos(id) ON DELETE CASCADE,
            result_json TEXT NOT NULL
        )""")
        if "003_v03_critical_fields" not in applied:
            mig_003 = config.MIGRATIONS_DIR / "003_v03_critical_fields.sql"
            if mig_003.is_file():
                conn.executescript(mig_003.read_text(encoding="utf-8"))
            existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(invoice_headers)").fetchall()}
            for col_name in ("invoice_number_raw", "invoice_number_normalized", "supplier_gstin_raw", "buyer_gstin_raw"):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE invoice_headers ADD COLUMN {col_name} TEXT")
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("003_v03_critical_fields", utc_now()),
            )
        # The visible header is authoritative. Flag historical disagreements for
        # review before retiring stale export overrides. Preserve archived files.
        if "004_header_sync" not in applied:
            for field in ("invoice_number", "supplier_gstin", "buyer_gstin"):
                for row in conn.execute(f"""SELECT group_id, {field}_raw AS old, {field} AS current
                                        FROM invoice_headers WHERE {field}_raw IS NOT NULL
                                        AND {field}_raw IS NOT {field}""").fetchall():
                    gid = row["group_id"]
                    conn.execute("UPDATE invoice_groups SET status='review' WHERE id=? AND status IN ('approved','exported')", (gid,))
                    conn.execute("""INSERT INTO validation_issues
                        (id,group_id,code,severity,category,field,message,acknowledged,created_at)
                        VALUES (?,?,'OCR_HEADER_REVIEW','review','invoice',?,?,0,?)""",
                        (new_id("iss"), gid, field, f"Check {field} against the photo. Previous export value was {row['old']!r}.", utc_now()))
                    conn.execute(f"UPDATE invoice_headers SET {field}_raw={field} WHERE group_id=?", (gid,))
            # Older versions could confirm the OCR value without updating
            # the invoice or discard a conflict during ordinary validation.
            from backend.critical_fields import normalize_identifier_for_search
            for row in conn.execute("SELECT group_id,invoice_number,supplier_gstin FROM invoice_headers").fetchall():
                conn.execute("UPDATE invoice_headers SET invoice_number_normalized=?, invoice_key=? WHERE group_id=?",
                             (normalize_identifier_for_search(row["invoice_number"]) or None,
                              invoice_key(row["supplier_gstin"], row["invoice_number"]), row["group_id"]))
            for field in ("invoice_number", "supplier_gstin", "buyer_gstin", "invoice_date", "order_number", "irn"):
                rows = conn.execute(f"""SELECT e.* FROM critical_field_evidence e
                    JOIN invoice_headers h ON h.group_id=e.group_id WHERE e.item_id IS NULL AND e.field_name=?
                    AND ((e.confirmed=1 AND e.raw_value IS NOT h.{field}) OR
                         (e.confirmed=0 AND e.ocr_value IS NOT NULL AND e.vision_value IS NOT NULL
                          AND e.ocr_value != e.vision_value))""", (field,)).fetchall()
                for row in rows:
                    gid = row["group_id"]
                    now = utc_now()
                    conn.execute("""UPDATE invoice_groups SET status='review',updated_at=?
                        WHERE id=? AND status IN ('approved','exported')""", (now, gid))
                    conn.execute("""UPDATE critical_field_evidence SET confirmed=0, confirmed_by=NULL, confirmed_at=NULL,
                        status='review',updated_at=? WHERE id=?""", (now, row["id"]))
                    conn.execute("""INSERT INTO validation_issues
                        (id,group_id,code,severity,category,field,message,acknowledged,created_at)
                        SELECT ?,?,'OCR_AI_CONFLICT','review','invoice',?,?,0,?
                        WHERE NOT EXISTS (SELECT 1 FROM validation_issues
                            WHERE group_id=? AND code='OCR_AI_CONFLICT' AND field=? AND acknowledged=0)""",
                        (new_id("iss"), gid, field, f"Check the previous OCR result for {field} against the photo.",
                         now, gid, field))
            conn.execute("INSERT INTO schema_migrations VALUES ('004_header_sync', ?)", (utc_now(),))
        conn.execute("""CREATE TABLE IF NOT EXISTS scan_jobs (
            session_id TEXT PRIMARY KEY REFERENCES scan_sessions(id) ON DELETE CASCADE,
            status TEXT NOT NULL, error TEXT, updated_at TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ocr_runs (
            group_id TEXT PRIMARY KEY REFERENCES invoice_groups(id) ON DELETE CASCADE,
            summary_json TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS auth_sessions (
            sid TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            name TEXT NOT NULL,
            role TEXT NOT NULL,
            pw_fp TEXT,
            created_at REAL NOT NULL,
            last_seen REAL NOT NULL,
            expires_at REAL NOT NULL
        )""")
        auth_cols = {r["name"] for r in conn.execute("PRAGMA table_info(auth_sessions)").fetchall()}
        if "pw_fp" not in auth_cols:
            conn.execute("ALTER TABLE auth_sessions ADD COLUMN pw_fp TEXT")
        if "005_invoice_layouts" not in applied:
            conn.execute((config.MIGRATIONS_DIR / "005_invoice_layouts.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('005_invoice_layouts', ?)", (utc_now(),))
        if "006_row_checks" not in applied:
            conn.execute((config.MIGRATIONS_DIR / "006_row_checks.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('006_row_checks', ?)", (utc_now(),))
        if "007_template_format_options" not in applied:
            tpl_cols = {r["name"] for r in conn.execute("PRAGMA table_info(csv_templates)").fetchall()}
            if "format_options_json" not in tpl_cols:
                conn.execute("ALTER TABLE csv_templates ADD COLUMN format_options_json TEXT")
            conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('007_template_format_options', ?)", (utc_now(),))
        conn.execute("""CREATE TABLE IF NOT EXISTS server_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")
        if not conn.execute("SELECT 1 FROM server_meta WHERE key='vault_id'").fetchone():
            conn.execute("INSERT OR IGNORE INTO server_meta (key, value) VALUES ('vault_id', ?)", (new_id("vlt"),))
        _seed_default_template(conn)


DEFAULT_FORMAT_OPTIONS: dict[str, Any] = {
    "derive_line_taxes": True,
    "decimal_mode": "preserve",       # "preserve" | "fixed_2" | "strip_zeros"
    "disc_percent_mode": "preserve",  # "preserve" | "integer" | "fixed_2"
}


def invoice_key(gstin: str | None, number: str | None) -> str | None:
    supplier, invoice = norm_gstin(gstin), norm_invoice_no(number)
    return f"{supplier}:{invoice}" if supplier and invoice else None


DEFAULT_COLUMN_MAP = {
    "invoice number": "header.invoice_number",
    "sales_org_code": "constant.value",
    "sale_org_name": "constant.value",
    "invoice date": "header.invoice_date",
    "item serial no": "item.row_number",
    "item_code": "item.material_code",
    "item_name": "item.item_name",
    "pack": "item.pack",
    "batchno": "item.batch_number",
    "expiry": "item.expiry_date",
    "billing_rate": "item.billing_rate",
    "ptr": "item.ptr",
    "pts": "item.pts",
    "mrp": "item.mrp",
    "disc %": "item.discount_percent",
    "qty": "item.paid_quantity",
    "bonus": "item.bonus_quantity",
    "payment due date": "header.due_date",
    "company name": "header.buyer_name",
    "customer code": "header.buyer_code",
    "round off": "header.round_off",
    "net amount": "item.net_amount",
    "cgst_rate": "item.cgst_rate",
    "cgst_amt": "item.cgst_amount",
    "igst_rate": "item.igst_rate",
    "igst_amt": "item.igst_amount",
    "sgst_rate": "item.sgst_rate",
    "sgst_amt": "item.sgst_amount",
    "hsn_code": "item.hsn_code",
    "total invoice amount": "header.invoice_total",
    "manufaturer name": "item.manufacturer_name",
    "manufacturer name": "item.manufacturer_name",
}


def auto_map_headers(headers: list[str], sample_row: list[str] | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for idx, col in enumerate(headers):
        key = col.strip().lower()
        source = DEFAULT_COLUMN_MAP.get(key, "blank")
        mapping[col] = source
        if source == "constant.value" and sample_row and idx < len(sample_row):
            val = str(sample_row[idx] or "").strip()
            if val:
                mapping[f"{col}__fixed"] = val
    return mapping


def _seed_default_template(conn: sqlite3.Connection) -> None:
    existing = conn.execute("SELECT COUNT(*) AS c FROM csv_templates").fetchone()["c"]
    if existing > 0:
        row = conn.execute("SELECT mapping_json FROM csv_templates WHERE id = 'tpl_mankind_default'").fetchone()
        if row:
            mapping = json_loads(row["mapping_json"], {})
            if mapping.get("Item Serial no") in (None, "", "blank"):
                mapping["Item Serial no"] = "item.row_number"
                conn.execute(
                    "UPDATE csv_templates SET mapping_json = ?, updated_at = ? WHERE id = 'tpl_mankind_default'",
                    (json_dumps(mapping), utc_now()),
                )
        return
    sample_path = config.TEMPLATES_DIR / "mankind_medivision_template.csv"
    if not sample_path.is_file():
        return
    text = sample_path.read_text(encoding="utf-8-sig")
    rows = [r for r in csv.reader(io.StringIO(text)) if any(cell.strip() for cell in r)]
    if not rows:
        return
    headers = [h.strip() for h in rows[0]]
    sample_row = rows[1] if len(rows) > 1 else []
    mapping = auto_map_headers(headers, sample_row)
    # Fixed epoch lets a customized default template from a phone backup replace a fresh seed.
    seed_ts = "2000-01-01T00:00:00.000000+00:00"
    conn.execute(
        """
        INSERT INTO csv_templates
        (id, name, supplier_id, source_filename, headers_json, sample_row_json, mapping_json, date_format, encoding, is_default, created_at, updated_at)
        VALUES (?, ?, NULL, ?, ?, ?, ?, NULL, 'utf-8-sig', 1, ?, ?)
        """,
        (
            "tpl_mankind_default",
            "Mankind · MediVision CSV",
            "mankind_medivision_template.csv",
            json_dumps(headers),
            json_dumps(sample_row),
            json_dumps(mapping),
            seed_ts,
            seed_ts,
        ),
    )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def serialize_photo(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["identity"] = json_loads(d.pop("identity_json", None), {})
    d["preprocess_notes"] = json_loads(d.pop("preprocess_notes_json", None), [])
    d["original_url"] = f"/api/photos/{d['id']}?variant=original"
    d["enhanced_url"] = f"/api/photos/{d['id']}?variant=enhanced"
    return d


def serialize_item(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["confidence"] = json_loads(d.pop("confidence_json", None), {})
    d["warnings"] = json_loads(d.pop("row_warnings_json", None), [])
    d["is_duplicate_flag"] = bool(d.get("is_duplicate_flag"))
    d["manually_edited"] = bool(d.get("manually_edited"))
    return d


def serialize_header(row: sqlite3.Row | None) -> dict[str, Any]:
    if not row:
        return {}
    d = dict(row)
    d["confidence"] = json_loads(d.pop("confidence_json", None), {})
    d.pop("invoice_key", None)
    d["source_pages"] = json_loads(d.pop("source_pages_json", None), [])
    return d


def serialize_template(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["headers"] = json_loads(d.pop("headers_json", None), [])
    d["sample_row"] = json_loads(d.pop("sample_row_json", None), [])
    d["mapping"] = json_loads(d.pop("mapping_json", None), {})
    raw_opts = json_loads(d.pop("format_options_json", None), {})
    d["format_options"] = {**DEFAULT_FORMAT_OPTIONS, **(raw_opts if isinstance(raw_opts, dict) else {})}
    d["is_default"] = bool(d.get("is_default"))
    return d


def serialize_supplier(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["scheme_rules"] = json_loads(d.pop("scheme_rules_json", None), {})
    d["validation_rules"] = json_loads(d.pop("validation_rules_json", None), {})
    d["product_code_map"] = json_loads(d.pop("product_code_map_json", None), {})
    d["corrections"] = json_loads(d.pop("corrections_json", None), [])
    return d


def get_session_detail(session_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN")
        srow = conn.execute("SELECT * FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not srow:
            return None
        session = dict(srow)
        photos = [
            serialize_photo(r)
            for r in conn.execute(
                "SELECT * FROM uploaded_photos WHERE session_id = ? ORDER BY upload_order ASC",
                (session_id,),
            ).fetchall()
        ]
        groups = []
        grows = conn.execute(
            "SELECT * FROM invoice_groups WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall()
        for grow in grows:
            groups.append(_load_group_detail(conn, grow))
        session["photos"] = photos
        session["groups"] = groups
        session["duplicate_uploads"] = sum(1 for p in photos if p.get("is_duplicate_of"))
        return session


def _load_group_detail(conn: sqlite3.Connection, grow: sqlite3.Row) -> dict[str, Any]:
    g = dict(grow)
    gid = g["id"]
    g["is_non_invoice"] = bool(g.get("is_non_invoice"))
    g["missing_pages"] = json_loads(g.pop("missing_pages_json", None), [])
    header_row = conn.execute("SELECT * FROM invoice_headers WHERE group_id = ?", (gid,)).fetchone()
    g["header"] = serialize_header(header_row)
    run = conn.execute("SELECT summary_json FROM ocr_runs WHERE group_id=?", (gid,)).fetchone()
    g["ocr_summary"] = json_loads(run[0], {}) if run else None
    pages = conn.execute(
        """
        SELECT ip.id AS invoice_page_id, ip.page_order, ip.printed_page_number,
               ip.printed_total_pages, ip.role, p.*
        FROM invoice_pages ip
        JOIN uploaded_photos p ON p.id = ip.photo_id
        WHERE ip.group_id = ?
        ORDER BY ip.page_order ASC
        """,
        (gid,),
    ).fetchall()
    g["pages"] = []
    for pr in pages:
        pd = serialize_photo(pr)
        pd["invoice_page_id"] = pr["invoice_page_id"]
        pd["page_order"] = pr["page_order"]
        pd["printed_page_number"] = pr["printed_page_number"]
        pd["printed_total_pages"] = pr["printed_total_pages"]
        pd["role"] = pr["role"]
        g["pages"].append(pd)
    batches = conn.execute(
        """SELECT id, group_id, batch_index, photo_ids_json, page_numbers_json, status, attempt_count,
                  provider, model, prompt_tokens, completion_tokens, error_message, started_at, finished_at
           FROM extraction_batches WHERE group_id = ? ORDER BY batch_index ASC""",
        (gid,),
    ).fetchall()
    if any((p.get("identity") or {}).get("layout") for p in g["pages"]):
        from backend.column_mapper import CHOICES
        g["layout_choices"] = list(CHOICES)
    g["batches"] = []
    for br in batches:
        bd = dict(br)
        bd["photo_ids"] = json_loads(bd.pop("photo_ids_json", None), [])
        bd["page_numbers"] = json_loads(bd.pop("page_numbers_json", None), [])
        bd.pop("raw_response_json", None)
        g["batches"].append(bd)
    items = conn.execute(
        "SELECT * FROM medicine_items WHERE group_id = ? ORDER BY COALESCE(source_page, 9999) ASC, item_order ASC, row_number ASC",
        (gid,),
    ).fetchall()
    g["items"] = [serialize_item(r) for r in items]
    g["row_checks"] = {r[0]: json_loads(r[1], {}) for r in conn.execute(
        "SELECT item_id,result_json FROM row_checks WHERE group_id=?", (gid,))}
    issues = conn.execute(
        "SELECT * FROM validation_issues WHERE group_id = ? ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'review' THEN 1 ELSE 2 END, created_at ASC",
        (gid,),
    ).fetchall()
    g["issues"] = [dict(r, requires_correction=r["code"] in CORRECTION_REQUIRED,
                        acknowledged=bool(r["acknowledged"]) and r["code"] not in CORRECTION_REQUIRED) for r in issues]
    # An OCR conflict can arrive after the original row checks.
    by_id = {it["id"]: it for it in g["items"]}
    for issue in g["issues"]:
        it = by_id.get(issue["item_id"])
        if it and not issue["acknowledged"] and it["row_status"] != "error":
            it["row_status"] = "error" if issue["severity"] == "error" else "review"
    approvals = conn.execute(
        "SELECT * FROM approval_records WHERE group_id = ? ORDER BY created_at DESC",
        (gid,),
    ).fetchall()
    g["approvals"] = [dict(r) for r in approvals]
    exports = conn.execute(
        "SELECT * FROM generated_exports WHERE group_id = ? ORDER BY created_at DESC",
        (gid,),
    ).fetchall()
    g["exports"] = [dict(r) for r in exports]
    g["counts"] = {
        "pages": len(g["pages"]),
        "items": len(g["items"]),
        "errors": sum(1 for i in g["issues"] if i["severity"] == "error" and not i["acknowledged"]),
        "reviews": sum(1 for i in g["issues"] if i["severity"] == "review" and not i["acknowledged"]),
        "failed_batches": sum(1 for b in g["batches"] if b["status"] == "failed"),
    }
    if not g["is_non_invoice"]:
        from backend.supplier_memory import get_supplier_memory_summary
        g["supplier_memory"] = get_supplier_memory_summary(conn, g)
    return g


def get_group_detail(group_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN")
        grow = conn.execute("SELECT * FROM invoice_groups WHERE id = ?", (group_id,)).fetchone()
        if not grow:
            return None
        return _load_group_detail(conn, grow)


def list_sessions(limit: int = 50, *, offset: int = 0, owner: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        conn.execute("BEGIN")
        sessions = {r["id"]: dict(r, groups=[]) for r in conn.execute(
            """SELECT * FROM scan_sessions WHERE (? IS NULL OR created_by=?)
               ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?""", (owner, owner, limit, offset)
        )}
        if sessions:
            placeholders = ",".join("?" for _ in sessions)
            for row in conn.execute(f"""
                SELECT g.session_id, g.id, g.label, g.status, g.is_non_invoice,
                       h.supplier_name, h.invoice_number, h.invoice_date,
                       (SELECT COUNT(*) FROM invoice_pages ip WHERE ip.group_id = g.id) AS page_count,
                       (SELECT COUNT(*) FROM medicine_items mi WHERE mi.group_id = g.id) AS item_count
                FROM invoice_groups g
                LEFT JOIN invoice_headers h ON h.group_id = g.id
                WHERE g.session_id IN ({placeholders})
                ORDER BY g.rowid
            """, tuple(sessions)):
                group = dict(row)
                sessions[group.pop("session_id")]["groups"].append(group)
        return list(sessions.values())
