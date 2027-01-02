from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import HTTPException

from backend import config, db
from backend.ai_client import AIExtractionError, call_json_completion, client_scope, ordered_jobs
from backend.grouping import group_photos_by_identity, norm_gstin, norm_invoice_no
from backend.preprocess import compute_sha256, image_file_to_data_url, preprocess_and_store
from backend.prompts import IDENTITY_SYSTEM_PROMPT, MEDICINE_EXTRACTION_SYSTEM_PROMPT, SINGLE_PAGE_SYSTEM_PROMPT
from backend.schemas import IdentityBatchResponse, MedicineBatchResponse, SinglePageResponse
from backend.validation import HEADER_AMOUNTS, to_decimal, validate_group
from backend.review_policy import CORRECTION_REQUIRED
from backend.ocr.discount_table import verify_discount_page

NON_ITEM_DOC_TYPES = {"signature_footer", "terms", "delivery_doc", "unrelated"}

HEADER_FIELDS = (
    "supplier_name",
    "supplier_gstin",
    "invoice_number",
    "invoice_date",
    "due_date",
    "buyer_name",
    "buyer_gstin",
    "buyer_code",
    "place_of_supply",
    "order_number",
    "irn",
    "taxable_total",
    "cgst_total",
    "sgst_total",
    "igst_total",
    "round_off",
    "invoice_total",
)

ITEM_FIELDS = (
    "material_code",
    "item_name",
    "hsn_code",
    "pack",
    "manufacturer_name",
    "batch_number",
    "manufacturing_date",
    "expiry_date",
    "invoice_quantity",
    "paid_quantity",
    "bonus_quantity",
    "purchase_rate",
    "billing_rate",
    "ptr",
    "pts",
    "mrp",
    "discount_percent",
    "discount_amount",
    "taxable_value",
    "cgst_rate",
    "cgst_amount",
    "sgst_rate",
    "sgst_amount",
    "igst_rate",
    "igst_amount",
    "net_amount",
)


def create_session_with_photos(
    *,
    files: list[tuple[str, str, bytes | Path]],
    created_by: str,
    title: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[str, bool]:
    """
    Create a ScanSession and persist Stage 1 preprocessed photos.
    Returns (session_id, was_existing_idempotent).
    """
    import hashlib

    idempotency_key = (idempotency_key or "").strip() or None
    digests = []
    for _, _, raw_or_path in files:
        if isinstance(raw_or_path, Path):
            h = hashlib.sha256()
            with raw_or_path.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    h.update(chunk)
            digests.append(h.hexdigest())
        else:
            digests.append(compute_sha256(raw_or_path))

    def find_existing(conn: Any) -> str | None:
        if not idempotency_key:
            return None
        existing = conn.execute("SELECT id, created_by FROM scan_sessions WHERE idempotency_key=?",
                                (idempotency_key,)).fetchone()
        if existing:
            previous = [r[0] for r in conn.execute(
                "SELECT sha256 FROM uploaded_photos WHERE session_id=? ORDER BY upload_order", (existing["id"],)
            )]
            if previous != digests or existing["created_by"] != created_by:
                raise HTTPException(409, "Upload key already used for a different scan.")
            return existing["id"]
        return None

    if idempotency_key:
        with db.get_conn() as conn:
            if existing_id := find_existing(conn):
                return existing_id, True

    session_id = db.new_id("ses")
    now = db.utc_now()
    prepared: dict[str, tuple[str, dict[str, Any]]] = {}

    prepared_rows: list[tuple[Any, ...]] = []
    last_angle: int | None = None
    saved = False
    try:
        for order, (filename, _content_type, raw_or_path) in enumerate(files, start=1):
            raw = raw_or_path.read_bytes() if isinstance(raw_or_path, Path) else raw_or_path
            photo_id = db.new_id("pht")
            ext = Path(filename or "page.jpg").suffix or ".jpg"
            digest = digests[order - 1]
            if digest in prepared:
                dup_of, prep = prepared[digest]
            else:
                dup_of = None
                prep = preprocess_and_store(raw, photo_id, original_ext=ext, digest=digest, preferred_angle=last_angle)
                if prep.get("rotation_angle") in (90, 180, 270):
                    last_angle = prep["rotation_angle"]
                prepared[digest] = (photo_id, prep)
            prepared_rows.append(
                (
                    photo_id,
                    session_id,
                    filename or f"page-{order}.jpg",
                    prep["content_type"],
                    len(raw),
                    prep["sha256"],
                    prep["width"],
                    prep["height"],
                    prep["original_path"],
                    prep["enhanced_path"],
                    order,
                    dup_of,
                    "unknown",
                    None,
                    None,
                    db.json_dumps(prep["notes"]),
                    now,
                )
            )

        with db.get_conn(write=True) as conn:
            if existing_id := find_existing(conn):
                return existing_id, True
            conn.execute(
                """
                INSERT INTO scan_sessions (id, created_by, status, title, idempotency_key, photo_count, created_at, updated_at)
                VALUES (?, ?, 'uploaded', ?, ?, ?, ?, ?)
                """,
                (session_id, created_by, title or f"Scan session ({len(files)} pages)", idempotency_key, len(files), now, now),
            )
            conn.executemany(
                """
                INSERT INTO uploaded_photos
                (id, session_id, original_filename, content_type, file_size, sha256, width, height,
                 original_path, enhanced_path, upload_order, is_duplicate_of, doc_type,
                 classification_confidence, identity_json, preprocess_notes_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                prepared_rows,
            )
        saved = True
    finally:
        if not saved:
            for _, prep in prepared.values():
                for key in ("original_path", "enhanced_path"):
                    Path(prep[key]).unlink(missing_ok=True)
    return session_id, False


def _find_matching_supplier(conn: Any, gstin: str | None) -> dict[str, Any] | None:
    from backend.supplier_memory import find_supplier_suggestion

    if not norm_gstin(gstin):
        return None
    hit = find_supplier_suggestion(conn, gstin, None)
    if not hit or hit["match_type"] != "gstin":
        return None
    row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (hit["supplier"]["id"],)).fetchone()
    return db.serialize_supplier(row) if row else None


def _default_template_id(conn: Any) -> str | None:
    row = conn.execute("SELECT id FROM csv_templates WHERE is_default = 1 ORDER BY updated_at DESC LIMIT 1").fetchone()
    if row:
        return row["id"]
    fallback = conn.execute("SELECT id FROM csv_templates ORDER BY created_at ASC LIMIT 1").fetchone()
    return fallback["id"] if fallback else None


def _create_batches_for_group(conn: Any, group_id: str, group_pages: list[dict[str, Any]],
                              *, one_per_page: bool = False) -> None:
    """Keep completed pages separate so rearranging them never re-extracts saved rows."""
    conn.execute("DELETE FROM extraction_batches WHERE group_id = ?", (group_id,))
    batches: list[list[dict[str, Any]]] = []
    for page in group_pages:
        if page["role"] != "invoice_page":
            continue
        if (one_per_page or not batches or len(batches[-1]) >= config.IMAGES_PER_REQUEST
                or batches[-1][0].get("done") != page.get("done")):
            batches.append([])
        batches[-1].append(page)

    for index, chunk in enumerate(batches):
        batch_id = db.new_id("bat")
        conn.execute("""
            INSERT INTO extraction_batches
            (id, group_id, batch_index, photo_ids_json, page_numbers_json, status)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (batch_id, group_id, index, db.json_dumps([p["id"] for p in chunk]),
              db.json_dumps([p["page_order"] for p in chunk]), "succeeded" if chunk[0].get("done") else "pending"))
        if chunk[0].get("done"):
            conn.executemany("""UPDATE medicine_items SET batch_id=?, source_page=?
                                WHERE group_id=? AND source_photo_id=?""",
                             [(batch_id, p["page_order"], group_id, p["id"]) for p in chunk])


def process_session(session_id: str, *, grid: bool = False) -> dict[str, Any]:
    """Reuse the provider connection across both stages and load the final session once."""
    with client_scope() as (client, cfg):
        if grid:
            cfg = dict(cfg, extraction_mode="grid", single_pass=True)
        classify_and_group_session(session_id, ai_client=client, ai_cfg=cfg, load_detail=False,
                                   read_items=bool(cfg.get("single_pass")))
        return extract_session(session_id, ai_client=client, ai_cfg=cfg)


def classify_and_group_session(session_id: str, *, ai_client: Any = None, ai_cfg: dict[str, Any] | None = None,
                               load_detail: bool = True, read_items: bool = False) -> dict[str, Any]:
    with db.get_conn(write=True) as conn:
        session = conn.execute("SELECT status FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not session:
            raise HTTPException(404, "Scan session not found.")
        if session["status"] == "classifying":
            raise HTTPException(409, "Classification is already running.")
        if conn.execute("SELECT 1 FROM invoice_groups WHERE session_id = ?", (session_id,)).fetchone():
            raise HTTPException(409, "This scan already has groups. Start a new scan to reclassify without losing edits.")
        photos = [db.serialize_photo(row) for row in conn.execute(
            "SELECT * FROM uploaded_photos WHERE session_id = ? ORDER BY upload_order", (session_id,)
        )]
        conn.execute("UPDATE scan_sessions SET status = 'classifying', updated_at = ? WHERE id = ?", (db.utc_now(), session_id))

    try:
        with client_scope(ai_client, ai_cfg) as (client, cfg):
            _classify_photos(session_id, photos, client, cfg, read_items)
    except Exception as exc:
        with db.get_conn(write=True) as conn:
            conn.execute("UPDATE scan_sessions SET status = 'failed', updated_at = ? WHERE id = ? AND status = 'classifying'",
                         (db.utc_now(), session_id))
        if isinstance(exc, AIExtractionError):
            raise HTTPException(502, f"{exc} Retry classification from scan history.") from exc
        if isinstance(exc, OSError):
            raise HTTPException(422, "Unable to read stored scan images.") from exc
        raise
    return (db.get_session_detail(session_id) or {}) if load_detail else {}


def _read_page(
    photo: dict[str, Any],
    client: Any,
    cfg: dict[str, Any],
    *,
    header_hint: list[str] | None = None,
    effort_override: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read one photo once. Do not give the model any other invoice's header or rows."""
    from backend import column_mapper
    from backend.einvoice_qr import decode_einvoice_qr
    from backend.prompts import GRID_PAGE_SYSTEM_PROMPT
    from backend.schemas import TableGridResponse

    grid_mode = cfg.get("extraction_mode") == "grid"
    prompt_text = (
        "Read the table and header from this photo."
        if grid_mode
        else "Transcribe this single page as JSON. Set source_page to 1."
    )
    if grid_mode and header_hint:
        prompt_text += (
            " If this page continues the same table or omits repeated column headings, reuse these exact columns in order: "
            + db.json_dumps(header_hint)
            + ". If this photo belongs to a different invoice with its own headings, read its own printed headings verbatim."
        )
    content = [
        {"type": "text", "text": prompt_text},
        {"type": "image_url", "image_url": {"url": image_file_to_data_url(photo["enhanced_path"])}},
    ]
    call_cfg = dict(cfg, effort_override=effort_override) if effort_override else cfg
    parsed, meta = call_json_completion(
        client, call_cfg, system_prompt=GRID_PAGE_SYSTEM_PROMPT if grid_mode else SINGLE_PAGE_SYSTEM_PROMPT,
        user_content=content, schema_cls=TableGridResponse if grid_mode else SinglePageResponse,
        stage_label=f"invoice photo {photo['upload_order']}",
    )
    layout = None
    if grid_mode:
        layout = column_mapper.layout_for(parsed)
        try:
            parsed = column_mapper.convert(parsed, layout["keys"])
        except ValueError as exc:
            raise AIExtractionError("Cannot align printed cells. Retry the page or use legacy extraction.") from exc
    else:
        verify_discount_page(parsed, photo["enhanced_path"], meta)
    qr = decode_einvoice_qr(photo["enhanced_path"], photo.get("original_path"))
    # Keep the raw provider JSON for audit and reuse the same header on resume.
    from backend.ocr.field_extractor import extract_labeled_fields, extract_page_marker, reconcile_page_header
    from backend.ocr.table_extractor import reconcile_subtotal_folded_rows, reconcile_trade_prices
    local = _load_client_ocr_result(photo["id"], 1)
    if local:
        located = extract_labeled_fields(local)
        changed = reconcile_page_header(parsed.header, located)
        # A repeated invoice/due date is not evidence for a competing purchase
        # order. Let the page with the actual reference supply it.
        order = located.get("order_number")
        if (order and parsed.header.order_number and parsed.header.order_number != order["value"]
                and parsed.header.order_number in (parsed.header.invoice_date, parsed.header.due_date)
                and order["confidence"] >= .9):
            parsed.header.order_number = None
            changed = True
        marker = extract_page_marker(local)
        if marker and (parsed.page_number != marker[0] or parsed.total_pages != marker[1]):
            parsed.page_number, parsed.total_pages = marker
            changed = True
        if (parsed.page_number and parsed.total_pages and parsed.page_number < parsed.total_pages
                and any(line.text.lower().strip() in ("carry forward", "carried forward") for line in local.lines)):
            parsed.header.invoice_total = None
            changed = True
        if not grid_mode and (reconcile_trade_prices(parsed.items, local) | reconcile_subtotal_folded_rows(parsed.items, local) or changed):
            meta["normalized_page"] = parsed.model_dump()
    if grid_mode:
        meta["normalized_page"] = parsed.model_dump()
    identity = parsed.identity().model_dump()
    if local:
        from backend.ocr.table_extractor import printed_total_quantity, rate_repair_candidates
        if parsed.page_number == parsed.total_pages and parsed.total_pages:
            qty = printed_total_quantity(local)
            if qty:
                identity["printed_quantity"] = qty
        if not grid_mode and any(row.discount_amount for row in parsed.items):
            meta["rate_candidates"] = rate_repair_candidates(parsed.items, local)
    if qr:
        identity["einvoice_qr"] = qr
    if layout and parsed.items:
        identity["layout"] = layout
    if parsed.printed_row_count is not None:
        identity["printed_row_count"] = parsed.printed_row_count
    row_nums = [int(it.row_number) for it in parsed.items if isinstance(it.row_number, int) and it.row_number > 0]
    if row_nums:
        identity["first_row_number"] = min(row_nums)
        identity["last_row_number"] = max(row_nums)
    # Cache by session-specific photo ID so failed sibling requests can be resumed.
    with db.get_conn(write=True) as conn:
        updated = conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?",
                               (db.json_dumps(identity), photo["id"]))
        if not updated.rowcount:
            raise HTTPException(409, "Scan removed during processing.")
        conn.execute("INSERT INTO pending_page_reads(photo_id,result_json) VALUES (?,?)",
                     (photo["id"], db.json_dumps(meta)))
    return {photo["id"]: identity}


def _apply_page_reads(conn: Any, gid: str, reads: dict[str, Any], photos: dict[str, Any]) -> None:
    """Apply validated per-photo results only after grouping determines invoice page order."""
    batches = conn.execute("SELECT * FROM extraction_batches WHERE group_id=? ORDER BY batch_index", (gid,)).fetchall()
    from backend import column_mapper
    from backend.schemas import TableGridResponse

    from backend.ocr.table_extractor import reconcile_invoice_quantity
    previous, pending = [], []
    for batch in batches:
        pid, = db.json_loads(batch["photo_ids_json"])
        if pid not in reads:
            continue
        page_number, = db.json_loads(batch["page_numbers_json"])
        meta = reads[pid]
        parsed = SinglePageResponse.model_validate(meta.get("normalized_page") or meta.get("checked_page") or meta["raw_json"])
        identity = photos[pid]["identity"]
        layout = identity.get("layout")
        if layout and "table_headers" in meta["raw_json"]:
            grid = TableGridResponse.model_validate(meta["raw_json"])
            skipped = column_mapper.exclude_section_totals(parsed, grid, layout["keys"], previous)
            if skipped:
                layout["section_totals"] = skipped
                identity["printed_row_count"] = parsed.printed_row_count
        previous.extend(row.model_dump() for row in parsed.items)
        pending.append((batch, pid, page_number, parsed, identity, meta))
    if len(pending) == len(batches):
        reconcile_invoice_quantity([(p, ident, meta) for _, _, _, p, ident, meta in pending])
    for batch, pid, page_number, parsed, identity, meta in pending:
        if identity.get("quantity_repair") or (identity.get("layout") or {}).get("section_totals"):
            conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?", (db.json_dumps(identity), pid))
        for row in parsed.items:
            row.source_page = page_number
        photo = {"id": pid, "identity_json": db.json_dumps(photos[pid]["identity"])}
        job = {"id": batch["id"], "group_id": gid, "pages": [(page_number, photo)]}
        conn.execute("UPDATE extraction_batches SET attempt_count=?, started_at=? WHERE id=?",
                     (meta["attempt_count"], db.utc_now(), batch["id"]))
        _save_batch(conn, job, parsed, meta)
    grow = conn.execute("SELECT supplier_id FROM invoice_groups WHERE id = ?", (gid,)).fetchone()
    if grow and grow["supplier_id"]:
        from backend.supplier_memory import apply_remembered_item_codes
        srow = conn.execute("SELECT * FROM suppliers WHERE id = ?", (grow["supplier_id"],)).fetchone()
        if srow:
            apply_remembered_item_codes(conn, dict(srow), gid)
    _validate_in_conn(conn, gid)


def _classify_photos(session_id: str, photo_rows: list[dict[str, Any]], ai_client: Any,
                     ai_cfg: dict[str, Any], read_items: bool) -> None:
    # Classify/identify only unique photos (duplicates inherit identity from their original to save tokens & prevent drift).
    unique_photos = [p for p in photo_rows if not p.get("is_duplicate_of") and not p.get("identity")]
    dup_map: dict[str, str] = {p["id"]: p["is_duplicate_of"] for p in photo_rows if p.get("is_duplicate_of")}
    identity_by_photo = {p["id"]: p["identity"] for p in photo_rows if p.get("identity")}

    batch_size = config.IMAGES_PER_REQUEST

    def classify_chunk(offset: int) -> dict[str, dict[str, Any]]:
        chunk = unique_photos[offset : offset + batch_size]
        labels = ", ".join(f"Image {idx} = photo_order {p['upload_order']}" for idx, p in enumerate(chunk, start=1))
        user_content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Classify and extract invoice identity for these {len(chunk)} image(s) INDEPENDENTLY. "
                    f"Labels: {labels}. Return one entry per image with matching photo_index (1..{len(chunk)})."
                ),
            }
        ]
        for p in chunk:
            user_content.append(
                {
                    "type": "image_url",
                    # Use a smaller 1280px copy for Stage 2/3 classification/identity to stay well under Groq's ITPM limit.
                    "image_url": {"url": image_file_to_data_url(p["enhanced_path"], max_dim=1280, quality=82)},
                }
            )
        parsed, _meta = call_json_completion(
            ai_client,
            ai_cfg,
            system_prompt=IDENTITY_SYSTEM_PROMPT,
            user_content=user_content,
            schema_cls=IdentityBatchResponse,
            stage_label=f"identity batch {offset // batch_size + 1}",
            max_tokens_override=min(350 * len(chunk), int(ai_cfg.get("max_completion_tokens", 8192))),
        )
        identities = {chunk[item.photo_index - 1]["id"]: item.model_dump() for item in parsed.pages}
        if parsed.warnings:
            identities[chunk[0]["id"]]["warnings"].extend(parsed.warnings)
        # Resume interrupted classification without paying again for successful photos.
        with db.get_conn(write=True) as conn:
            conn.executemany("UPDATE uploaded_photos SET identity_json=? WHERE id=?",
                             [(db.json_dumps(ident), pid) for pid, ident in identities.items()])
        return identities

    if read_items:
        def read_one(photo: dict[str, Any]) -> tuple[dict[str, dict[str, Any]] | None, Exception | None]:
            try:
                return _read_page(photo, ai_client, ai_cfg), None
            except Exception as exc:
                return None, exc

        outcomes = ordered_jobs(read_one, unique_photos)
        results = [ident for ident, err in outcomes if err is None and ident is not None]
        first_err = next((err for _, err in outcomes if err is not None), None)
        if first_err is not None:
            raise first_err
    else:
        results = ordered_jobs(classify_chunk, range(0, len(unique_photos), batch_size))
    for identities in results:
        identity_by_photo.update(identities)

    # Copy identity onto duplicate uploads so they appear inside the same group and get flagged.
    for dup_id, orig_id in dup_map.items():
        if orig_id in identity_by_photo:
            identity_by_photo[dup_id] = dict(identity_by_photo[orig_id])

    # Persist identities on photos before grouping.
    with db.get_conn(write=True) as conn:
        if not conn.execute("SELECT 1 FROM scan_sessions WHERE id = ? AND status = 'classifying'", (session_id,)).fetchone():
            raise HTTPException(409, "Scan removed during classification.")
        for p in photo_rows:
            ident = identity_by_photo.get(p["id"], {})
            p["identity"] = ident
            p["doc_type"] = ident.get("doc_type", "unknown")
            p["classification_confidence"] = ident.get("classification_confidence")
            conn.execute(
                """
                UPDATE uploaded_photos
                SET doc_type = ?, classification_confidence = ?, identity_json = ?
                WHERE id = ?
                """,
                (p["doc_type"], p["classification_confidence"], db.json_dumps(ident), p["id"]),
            )

        reads = {row["photo_id"]: db.json_loads(row["result_json"]) for row in conn.execute(
            """SELECT r.* FROM pending_page_reads r JOIN uploaded_photos p ON r.photo_id=p.id
               WHERE p.session_id=?""", (session_id,)
        )}
        by_id = {photo["id"]: photo for photo in photo_rows}
        read_groups = []
        grouped = group_photos_by_identity(photo_rows)
        default_tpl = _default_template_id(conn)
        now = db.utc_now()

        for g in grouped:
            gid = db.new_id("grp")
            supplier = _find_matching_supplier(conn, g.get("supplier_gstin"))
            supplier_id = supplier["id"] if supplier else None
            template_id = (supplier.get("default_template_id") if supplier else None) or default_tpl

            conn.execute(
                """
                INSERT INTO invoice_groups
                (id, session_id, label, status, grouping_confidence, grouping_reason, supplier_id, template_id,
                 is_non_invoice, expected_total_pages, missing_pages_json, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, '[]', ?, ?)
                """,
                (
                    gid,
                    session_id,
                    g["label"],
                    g["grouping_confidence"],
                    g["grouping_reason"],
                    supplier_id,
                    template_id,
                    1 if g["is_non_invoice"] else 0,
                    g.get("expected_total_pages"),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO invoice_headers
                (group_id, supplier_name, supplier_gstin, invoice_number, invoice_date,
                 buyer_name, buyer_gstin, order_number, irn, confidence_json, source_pages_json, updated_at, invoice_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '[]', ?, ?)
                """,
                (
                    gid,
                    g.get("supplier_name"),
                    g.get("supplier_gstin"),
                    g.get("invoice_number"),
                    g.get("invoice_date"),
                    g.get("buyer_name"),
                    g.get("buyer_gstin"),
                    g.get("order_number"),
                    g.get("irn"),
                    now,
                    db.invoice_key(g.get("supplier_gstin"), g.get("invoice_number")),
                ),
            )

            active_group_photos = [p for p in g["photos"] if not p.get("is_duplicate_of") and not g["is_non_invoice"]]
            page_nums = [(p.get("identity") or {}).get("page_number") for p in active_group_photos]
            first_rows = [(p.get("identity") or {}).get("first_row_number") for p in active_group_photos]
            resolve_by_rows = (
                len(active_group_photos) >= 2
                and len(set(page_nums)) < len(active_group_photos)
                and all(isinstance(r, int) for r in first_rows)
                and len(set(first_rows)) == len(active_group_photos)
            )
            group_pages_meta: list[dict[str, Any]] = []
            for order_idx, p in enumerate(g["photos"], start=1):
                ident = p.get("identity") or {}
                role = "non_invoice" if g["is_non_invoice"] else "invoice_page"
                printed_num = order_idx if (resolve_by_rows and role == "invoice_page" and not p.get("is_duplicate_of")) else ident.get("page_number")
                conn.execute(
                    """
                    INSERT INTO invoice_pages
                    (id, group_id, photo_id, page_order, printed_page_number, printed_total_pages, role)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        db.new_id("ipg"),
                        gid,
                        p["id"],
                        order_idx,
                        printed_num,
                        ident.get("total_pages"),
                        role,
                    ),
                )
                group_pages_meta.append({"id": p["id"], "page_order": order_idx, "role": role})

            if not g["is_non_invoice"]:
                cached = any(page["id"] in reads for page in group_pages_meta)
                _create_batches_for_group(conn, gid, group_pages_meta, one_per_page=cached)
                if cached:
                    read_groups.append(gid)

        conn.execute("UPDATE scan_sessions SET status = 'grouped', updated_at = ? WHERE id = ?", (now, session_id))
        for gid in read_groups:
            _apply_page_reads(conn, gid, reads, by_id)
        if reads:
            conn.executemany("DELETE FROM pending_page_reads WHERE photo_id=?", [(pid,) for pid in reads])


def _claim_batches(session_id: str | None, group_id: str | None, batch_id: str | None) -> list[dict[str, Any]]:
    """Reserve work in a short transaction. Concurrent requests cannot claim it twice."""
    with db.get_conn(write=True) as conn:
        if batch_id:
            row = conn.execute("SELECT group_id, status FROM extraction_batches WHERE id = ?", (batch_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Batch not found.")
            if row["status"] not in ("pending", "failed"):
                raise HTTPException(409, "Only pending or failed batches can be retried.")
            group_id = row["group_id"]
        if group_id:
            row = conn.execute("SELECT session_id, status FROM invoice_groups WHERE id = ?", (group_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Invoice group not found.")
            if row["status"] == "cancelled":
                raise HTTPException(409, "Invoice group was cancelled.")
            session_id = row["session_id"]
        session = conn.execute("SELECT status FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not session:
            raise HTTPException(404, "Scan session not found.")
        if session["status"] in ("classifying", "uploaded", "failed"):
            raise HTTPException(409, "Finish invoice classification first.")
        rows = conn.execute("""
            SELECT b.id, b.group_id, b.status, b.photo_ids_json, b.page_numbers_json,
                   h.supplier_name, h.supplier_gstin, h.invoice_number
            FROM invoice_groups g JOIN extraction_batches b ON b.group_id = g.id
            JOIN invoice_headers h ON h.group_id = g.id
            WHERE g.session_id = ? AND g.is_non_invoice = 0 AND g.status != 'cancelled'
              AND (? IS NULL OR g.id = ?) AND b.status IN ('pending','failed','running')
            ORDER BY g.rowid, b.batch_index
        """, (session_id, group_id, group_id)).fetchall()
        if any(row["status"] == "running" for row in rows):
            raise HTTPException(409, "Extraction is already running.")
        if not rows:
            _refresh_session_status_in_conn(conn, session_id)
            return []
        photos = {r["id"]: r for r in conn.execute(
            "SELECT id, enhanced_path, doc_type, identity_json, is_duplicate_of FROM uploaded_photos WHERE session_id = ?",
            (session_id,),
        )}
        jobs = []
        now = db.utc_now()
        for row in rows:
            if batch_id and batch_id != row["id"]:
                continue
            pages = []
            for number, pid in zip(db.json_loads(row["page_numbers_json"]), db.json_loads(row["photo_ids_json"]), strict=True):
                photo = photos.get(pid)
                if not photo:
                    raise HTTPException(409, "A batch references a missing photo.")
                if photo["is_duplicate_of"]:
                    continue
                if photo["doc_type"] in NON_ITEM_DOC_TYPES and not db.json_loads(photo["identity_json"], {}).get("has_medicine_rows"):
                    continue
                pages.append((number, photo))
            context = (f"Known invoice context: Supplier='{row['supplier_name'] or 'unknown'}', "
                       f"GSTIN='{row['supplier_gstin'] or 'unknown'}', Invoice='{row['invoice_number'] or 'unknown'}'. ")
            jobs.append(dict(id=row["id"], group_id=row["group_id"], pages=pages, context=context))
            conn.execute("""UPDATE extraction_batches SET status='running', attempt_count=attempt_count+1,
                            started_at=?, finished_at=NULL, error_message=NULL WHERE id=?""", (now, row["id"]))
        for gid in {job["group_id"] for job in jobs}:
            conn.execute("UPDATE invoice_groups SET status='processing', updated_at=? WHERE id=?", (now, gid))
        conn.execute("UPDATE scan_sessions SET status='processing', updated_at=? WHERE id=?", (now, session_id))
        return jobs


def _commit_batches(jobs: list[dict[str, Any]], results: list[Any], *, provider: str | None = None, model: str | None = None) -> list[dict[str, Any]]:
    outcomes = []
    with db.get_conn(write=True) as conn:
        changed = set()
        for job, result in zip(jobs, results, strict=True):
            bid = job["id"]
            if not conn.execute("SELECT 1 FROM extraction_batches WHERE id=? AND status='running'", (bid,)).fetchone():
                outcomes.append({"status": "cancelled"})
                continue
            changed.add(job["group_id"])
            conn.execute("SAVEPOINT batch")
            try:
                if isinstance(result, AIExtractionError):
                    raise result
                if result is None:
                    conn.execute("UPDATE extraction_batches SET status='succeeded', finished_at=? WHERE id=?", (db.utc_now(), bid))
                else:
                    _save_batch(conn, job, *result)
                outcomes.append({"status": "succeeded", "items": len(result[0].items) if result else 0})
            except AIExtractionError as exc:
                conn.execute("ROLLBACK TO batch")
                err_msg = str(exc)
                meta_parts = []
                if exc.http_status is not None and f"HTTP {exc.http_status}" not in err_msg:
                    meta_parts.append(f"HTTP {exc.http_status}")
                if exc.finish_reason and f"finish={exc.finish_reason}" not in err_msg:
                    meta_parts.append(f"finish={exc.finish_reason}")
                if exc.attempt_count is not None and "attempt(s)" not in err_msg:
                    meta_parts.append(f"attempts={exc.attempt_count}")
                if meta_parts:
                    err_msg = f"{err_msg} [{' '.join(meta_parts)}]"
                conn.execute("""UPDATE extraction_batches SET status='failed',
                                provider=COALESCE(?, provider), model=COALESCE(?, model),
                                error_message=?, raw_response_json=?, finished_at=? WHERE id=?""",
                             (provider, model, err_msg, exc.raw_text, db.utc_now(), bid))
                outcomes.append({"status": "failed", "error": err_msg})
            finally:
                conn.execute("RELEASE batch")
        from backend import column_mapper
        for gid in changed:
            column_mapper.promote_group_quantities(conn, gid)
            _validate_in_conn(conn, gid)
    return outcomes


def _run_extraction(*, session_id: str | None = None, group_id: str | None = None, batch_id: str | None = None,
                    ai_client: Any = None, ai_cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    jobs = _claim_batches(session_id, group_id, batch_id)
    if not jobs:
        return []
    used_provider: str | None = str(ai_cfg.get("provider")) if ai_cfg and ai_cfg.get("provider") else None
    used_model: str | None = str(ai_cfg.get("model")) if ai_cfg and ai_cfg.get("model") else None

    def run(job: dict[str, Any]):
        if not job["pages"]:
            return None
        with db.get_conn() as conn:
            if not conn.execute("SELECT 1 FROM extraction_batches WHERE id=? AND status='running'", (job["id"],)).fetchone():
                return None
        try:
            return _extract_batch(job, client, cfg)
        except AIExtractionError as exc:
            return exc
        except OSError:
            return AIExtractionError("Could not read the stored invoice image.")

    try:
        if any(job["pages"] for job in jobs):
            with client_scope(ai_client, ai_cfg) as (client, cfg):
                used_provider = str(cfg.get("provider")) if cfg.get("provider") else used_provider
                used_model = str(cfg.get("model")) if cfg.get("model") else used_model
                results = ordered_jobs(run, jobs)
        else:
            results = [None] * len(jobs)
        return _commit_batches(jobs, results, provider=used_provider, model=used_model)
    except Exception:
        _commit_batches(jobs, [AIExtractionError("Extraction interrupted. Check settings and retry.")] * len(jobs),
                        provider=used_provider, model=used_model)
        raise


def run_batch_extraction(batch_id: str, *, ai_client: Any = None, ai_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    result = _run_extraction(batch_id=batch_id, ai_client=ai_client, ai_cfg=ai_cfg)[0]
    if result["status"] == "succeeded":
        with db.get_conn() as conn:
            row = conn.execute("SELECT group_id FROM extraction_batches WHERE id=?", (batch_id,)).fetchone()
        if row:
            try:
                run_ocr_stage_for_group(row["group_id"])
            except Exception:
                logger.exception("OCR failed after batch retry")
    return result


_ESCALATION_ISSUE_CODES = {
    "TAXABLE_TOTAL_MISMATCH",
    "CGST_TOTAL_MISMATCH",
    "SGST_TOTAL_MISMATCH",
    "IGST_TOTAL_MISMATCH",
    "INVOICE_TOTAL_MISMATCH",
    "ITEM_TAX_SUM_MISMATCH",
    "TAX_RATE_MISMATCH",
    "BATCH_LOOKS_LIKE_DATE",
}


def _count_escalation_flags(group_id: str) -> int:
    with db.get_conn() as conn:
        placeholders = ",".join("?" for _ in _ESCALATION_ISSUE_CODES)
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM validation_issues WHERE group_id = ? AND code IN ({placeholders})",
            [group_id, *_ESCALATION_ISSUE_CODES],
        ).fetchone()
        return int(row["c"]) if row else 0


def _count_dense_batches(group_id: str, threshold: int) -> bool:
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(cnt) AS m FROM (SELECT COUNT(*) AS cnt FROM medicine_items WHERE group_id = ? GROUP BY batch_id)",
            (group_id,),
        ).fetchone()
        return bool(row and row["m"] is not None and int(row["m"]) >= threshold)


def _maybe_escalate_groups(session_id: str | None, group_id: str | None, ai_client: Any, ai_cfg: dict[str, Any] | None) -> None:
    """Auto-retry dense or math-mismatched invoice groups once using GEMINI_ESCALATION_MODEL, keeping the better result."""
    cfg = ai_cfg or config.get_ai_settings()
    esc_model = str(cfg.get("escalation_model") or "").strip()
    if cfg.get("extraction_mode") == "grid":
        # Full-page legacy retries would discard the positional data and saved layout.
        return
    if cfg.get("provider") != "gemini" or not esc_model or esc_model == cfg.get("model"):
        return
    threshold = int(cfg.get("dense_row_threshold") or 10)
    with db.get_conn() as conn:
        if group_id:
            gids = [group_id]
        elif session_id:
            gids = [r["id"] for r in conn.execute("SELECT id FROM invoice_groups WHERE session_id = ? AND is_non_invoice = 0 AND status NOT IN ('cancelled','approved','exported')", (session_id,)).fetchall()]
        else:
            return
    for gid in gids:
        before_flags = _count_escalation_flags(gid)
        is_dense = _count_dense_batches(gid, threshold)
        if before_flags == 0 and not is_dense:
            continue
        esc_cfg = {**cfg, "model": esc_model}
        with db.get_conn() as conn:
            batch_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM extraction_batches WHERE group_id = ? AND status = 'succeeded' AND COALESCE(model, '') != ?",
                    (gid, esc_model),
                ).fetchall()
            ]
        for bid in batch_ids:
            try:
                _compare_escalation(gid, bid, ai_client, esc_cfg)
            except Exception as exc:
                logger.warning("Escalation skipped for %s (%s)", bid, type(exc).__name__)


def _compare_escalation(gid, bid, ai_client, cfg):
    """Evaluate outside the write transaction. Only commit an improvement."""
    group = db.get_group_detail(gid)
    if (not group or group["approvals"] or group["status"] in ("processing", "cancelled")
            or any(it["manually_edited"] for it in group["items"])):
        return
    batch = next((b for b in group["batches"] if b["id"] == bid and b["status"] == "succeeded"), None)
    if not batch or any(p["id"] in batch["photo_ids"] and (p.get("identity") or {}).get("layout")
                        for p in group["pages"]):
        return
    pages = [(page["page_order"], dict(page, identity_json=db.json_dumps(page["identity"])))
             for page in group["pages"] if page["id"] in batch["photo_ids"] and not page["is_duplicate_of"]]
    if not pages:
        return
    job = dict(group_id=gid, id=bid, pages=pages, context="Recheck this invoice against the supplied pages.")
    with client_scope(ai_client, cfg) as (client, settings):
        parsed, meta = ordered_jobs(lambda j: _extract_batch(j, client, settings), [job])[0]
    with db.get_conn(write=True) as conn:
        current = conn.execute("SELECT updated_at FROM invoice_groups WHERE id=?", (gid,)).fetchone()
        if not current or current[0] != group["updated_at"]:
            return
        def quality():
            issues = list(conn.execute("SELECT severity,code FROM validation_issues WHERE group_id=?", (gid,)))
            return (sum(r["severity"] == "error" for r in issues),
                    sum(r["code"] in _ESCALATION_ISSUE_CODES for r in issues), len(issues))
        before = quality()
        previous = conn.execute("SELECT COUNT(*) FROM medicine_items WHERE batch_id=?", (bid,)).fetchone()[0]
        if len(parsed.items) < previous:
            return
        conn.execute("SAVEPOINT candidate")
        _save_batch(conn, job, parsed, meta)
        _validate_in_conn(conn, gid)
        after = quality()
        if after >= before or any(new > old for new, old in zip(after, before)):
            conn.execute("ROLLBACK TO candidate")
        else:
            conn.execute("UPDATE extraction_batches SET attempt_count=attempt_count+1 WHERE id=?", (bid,))
        conn.execute("RELEASE candidate")


def _load_client_ocr_result(photo_id: str, page_number: int) -> Any | None:
    """
    Load and validate a submitted on-device PaddleOCR result from `ocr_cache`.
    Returns an OcrPageResult (with OcrLine/OcrWord populated) or None if missing/invalid.
    """
    from backend.ocr.base import OcrLine, OcrPageResult, OcrWord

    with db.get_conn() as conn:
        row = conn.execute(
            """SELECT c.engine, c.result_json, p.width, p.height, p.enhanced_path FROM ocr_cache c JOIN uploaded_photos p ON p.id=c.photo_id
               WHERE c.photo_id = ? AND c.engine = 'paddleocr-js'""",
            (photo_id,),
        ).fetchone()
    if not row:
        return None
    data = db.json_loads(row["result_json"], None)
    if not isinstance(data, dict) or data.get("engine") != "paddleocr-js":
        return None
    width = int(data.get("width") or 0)
    height = int(data.get("height") or 0)
    orig_width = int(data.get("orig_width") or width)
    orig_height = int(data.get("orig_height") or height)
    size = row["width"], row["height"]
    enhanced = data.get("variant") == "enhanced"
    if enhanced:
        from PIL import Image
        try:
            with Image.open(row["enhanced_path"]) as source:
                size = source.size
        except (OSError, TypeError):
            return None
    if width <= 0 or height <= 0 or (orig_width, orig_height) != size:
        return None

    lines: list[OcrLine] = []
    words: list[OcrWord] = []
    for raw_ln in data.get("lines") or []:
        text = raw_ln.get("text")
        bbox = raw_ln.get("bbox")
        orig_bbox = raw_ln.get("orig_bbox") or bbox
        if not isinstance(text, str) or not text or not isinstance(bbox, list) or len(bbox) != 4:
            continue
        conf = float(raw_ln.get("confidence") or 0.0)
        bbox_int = [int(v) for v in bbox]
        orig_bbox_int = [int(v) for v in orig_bbox] if isinstance(orig_bbox, list) and len(orig_bbox) == 4 else bbox_int
        # Synthesize coarse word boxes proportionally so existing layout/table/critical-field extractors work seamlessly.
        tokens = text.split()
        ln_words: list[OcrWord] = []
        if tokens:
            span = max(1, bbox_int[2] - bbox_int[0])
            ospan = max(1, orig_bbox_int[2] - orig_bbox_int[0])
            total_chars = max(1, sum(len(t) for t in tokens))
            cursor = 0
            for t in tokens:
                fx1 = cursor / total_chars
                cursor += len(t)
                fx2 = cursor / total_chars
                wb = [
                    bbox_int[0] + round(span * fx1),
                    bbox_int[1],
                    bbox_int[0] + round(span * fx2),
                    bbox_int[3],
                ]
                owb = [
                    orig_bbox_int[0] + round(ospan * fx1),
                    orig_bbox_int[1],
                    orig_bbox_int[0] + round(ospan * fx2),
                    orig_bbox_int[3],
                ]
                w = OcrWord(text=t, bbox=wb, orig_bbox=owb, confidence=conf)
                ln_words.append(w)
                words.append(w)
        lines.append(OcrLine(text=text, bbox=bbox_int, orig_bbox=orig_bbox_int, confidence=conf, words=ln_words))

    if not words:
        return None
    return OcrPageResult(
        engine="paddleocr-js",
        image_variant="enhanced" if enhanced else "original",
        page_number=page_number,
        width=width,
        height=height,
        orig_width=orig_width,
        orig_height=orig_height,
        full_text=data.get("full_text") or "\n".join(ln.text for ln in lines),
        words=words,
        lines=lines,
        warnings=list(data.get("warnings") or []),
    )


def _norm_compare(val: Any) -> str:
    return "".join(ch for ch in str(val or "").upper() if ch.isalnum())


def _ocr_equal(field: str, left: str, right: str) -> bool:
    if field == "item_name":
        # Preserve dosage numbers, decimal points and separators.
        def name(text):
            return re.sub(r"\s*([-\/])\s*", r"\1", " ".join(text.casefold().split()))
        return name(left) == name(right)
    if field == "expiry_date":
        from backend.critical_fields import parse_date_preserve_raw
        a, b = (parse_date_preserve_raw(v)["normalized"] for v in (left, right))
        if a and b:
            return a == b
    elif field not in ("batch_number", "item_name", "hsn_code"):
        a, b = to_decimal(left), to_decimal(right)
        if a is not None and b is not None:
            return a == b
    return left.strip().casefold() == right.strip().casefold()


def _match_ocr_row(row, items, used):
    from difflib import SequenceMatcher
    candidates = []
    name = _norm_compare(row.item_name_raw)
    for item in items:
        if item["id"] in used or (item.get("source_page") or 1) != row.source_page:
            continue
        other = _norm_compare(item.get("item_name"))
        exact = bool(row.batch_number_raw and _ocr_equal("batch_number", row.batch_number_raw, item.get("batch_number") or ""))
        similarity = SequenceMatcher(None, name, other).ratio() if name and other else 0
        serial = bool(row.row_number and item.get("row_number") == row.row_number)
        if exact or similarity >= .90 or (serial and similarity >= .65):
            candidates.append(((exact, similarity == 1, serial, similarity), item))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
        return None
    return candidates[0][1]


def run_ocr_stage_for_group(group_id: str, *, ocr_engine: Any = None) -> dict[str, Any]:
    """
    Automatic v0.6 OCR integration stage.

    Priority per page:
      1. Valid on-device `paddleocr-js` results with readable text and header labels.
      2. Server OCR fallback for missing or weak readings, retaining the stronger result.

    Never returns early if server OCR is unavailable when client OCR results exist.
    Reconciles both critical header fields AND reconstructed medicine rows against Vision AI
    without silently overwriting or duplicating rows.
    """
    from backend import critical_fields
    from backend.ocr import extract_table_rows_from_ocr, get_ocr_adapter

    group = db.get_group_detail(group_id)
    if not group or group.get("is_non_invoice"):
        return {"engine": "none", "engines_used": {}, "bypassed_server_ocr": 0, "pages_scanned": 0, "evidence_count": 0, "ocr_rows": 0}

    pages = [p for p in (group.get("pages") or []) if p.get("role", "invoice_page") == "invoice_page" and not p.get("is_duplicate_of")]
    if not pages:
        return {"engine": "none", "engines_used": {}, "bypassed_server_ocr": 0, "pages_scanned": 0, "evidence_count": 0, "ocr_rows": 0}

    server_engine = ocr_engine
    server_engine_loaded = ocr_engine is not None
    now = db.utc_now()
    header = group.get("header") or {}
    vision_items = group.get("items") or []
    total_ocr_rows = 0
    all_ocr_rows: list[Any] = []
    row_evidence = {}
    page_sizes = {}
    all_reconciled: dict[str, tuple[dict[str, Any], str]] = {}
    engines_used: dict[str, str] = {}
    bypassed_server_ocr = 0
    pages_scanned = 0

    for page in pages:
        photo_id = page["id"]
        photo_path = page.get("enhanced_path") or page.get("original_path")
        pnum = int(page.get("page_order") or 1)

        local = _load_client_ocr_result(photo_id, pnum)
        ocr_result = local
        # Retry weak readings on the oriented copy. A server failure must not
        # discard a useful local result or change the crop coordinate system.
        def quality(result):
            good = [line for line in result.lines if line.text.strip() and line.confidence >= .6]
            return len(critical_fields.find_labeled_field_bboxes(result)), len(good)

        fields, good_lines = quality(local) if local else (0, 0)
        if local is None or (max(page["width"], page["height"]) >= 800 and (good_lines < 5 or fields < 2)):
            if not server_engine_loaded:
                server_engine = get_ocr_adapter()
                server_engine_loaded = True
            if server_engine and server_engine.available() and photo_path and Path(photo_path).is_file():
                try:
                    candidate = server_engine.recognize_image(photo_path, page_number=pnum)
                except Exception:
                    if local is None:
                        raise
                    logger.warning("Supplementary OCR unavailable for page %d", pnum)
                    candidate = None
                if candidate and any(line.text.strip() for line in candidate.lines) and (
                    local is None or quality(candidate) > (fields, good_lines)
                ):
                    ocr_result = candidate
                    with db.get_conn(write=True) as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO ocr_cache (photo_id, engine, result_json, created_at) VALUES (?, ?, ?, ?)",
                            (photo_id, server_engine.name, db.json_dumps(candidate.to_dict()), now),
                        )
        if ocr_result is None:
            continue
        if ocr_result is local:
            if local.image_variant == "original":
                photo_path = page["original_path"]
            bypassed_server_ocr += 1
        engines_used[photo_id] = "paddleocr-js" if ocr_result is local else server_engine.name

        page_sizes[photo_id] = (ocr_result.height, photo_path == page.get("original_path"))
        pages_scanned += 1
        ocr_rows = extract_table_rows_from_ocr(ocr_result, photo_id=photo_id)
        total_ocr_rows += len(ocr_rows)
        all_ocr_rows.extend(ocr_rows)
        located = critical_fields.find_labeled_field_bboxes(ocr_result)

        for field_name in ("invoice_number", "supplier_gstin", "buyer_gstin", "invoice_date", "order_number"):
            if field_name in all_reconciled and all_reconciled[field_name][0].get("ocr_value"):
                continue
            loc = located.get(field_name)
            scaled_bbox = None
            if loc and loc.get("bbox"):
                from backend.ocr.base import scale_bbox as _scale_bbox
                raw_bbox = loc["bbox"]
                if photo_path and Path(photo_path).is_file() and ocr_result.width > 0 and ocr_result.height > 0:
                    try:
                        from PIL import Image as _PILImage
                        if ocr_result.engine == "paddleocr-js":
                            tw, th = ocr_result.orig_width, ocr_result.orig_height
                        else:
                            with _PILImage.open(photo_path) as _im:
                                tw, th = _im.size
                        scaled_bbox = _scale_bbox(raw_bbox, (ocr_result.width, ocr_result.height), (tw, th))
                    except Exception:
                        scaled_bbox = raw_bbox
                else:
                    scaled_bbox = raw_bbox
            rec = critical_fields.reconcile_field_candidates(
                field_name=field_name,
                ocr_value=loc["value"] if loc else None,
                vision_value=header.get(field_name),
                ocr_confidence=loc["confidence"] if loc else None,
                source_page=pnum,
                source_photo_id=photo_id,
                source_bbox=scaled_bbox,
            )
            if field_name not in all_reconciled or rec.get("ocr_value"):
                all_reconciled[field_name] = (rec, photo_path or "")

    # Reconcile OCR table rows against Vision AI medicine_items (read-only flags, never silently insert/duplicate).
    used_items = set()
    row_conflicts: list[tuple[str | None, str, str]] = []
    extra_candidates: list[tuple[int, str]] = []
    for orow in all_ocr_rows:
        o_batch = _norm_compare(orow.batch_number_raw)
        o_name = _norm_compare(orow.item_name_raw)
        if not o_batch and len(o_name) < 4:
            continue
        if orow.warnings:
            extra_candidates.append((orow.source_page, f"Page {orow.source_page}, row {orow.row_number}: check the unlabelled columns against the photo."))
            continue
        matched = _match_ocr_row(orow, vision_items, used_items)
        if matched is None:
            raw_name = (orow.item_name_raw or "").strip()
            raw_batch = (orow.batch_number_raw or "").strip()
            # Skip garbled multi-row Tesseract blobs (e.g. 6 merged rows with 4+ batch tokens).
            if len(raw_name) > 90 or len(raw_batch.split()) > 3:
                continue
            if raw_name and orow.ocr_confidence >= 0.45:
                extra_candidates.append(
                    (int(orow.source_page or 1), f"Page {orow.source_page}: OCR detected '{raw_name}' (batch: {raw_batch or '—'}) not matched to an AI row. Review before adding.")
                )
            continue
        used_items.add(matched["id"])
        disputes = {}
        if orow.bbox and orow.source_photo_id in page_sizes:
            height, original = page_sizes[orow.source_photo_id]
            pad = min((orow.bbox[3] - orow.bbox[1]) * .20, height * .012)
            if height and 0 < pad < height * .08:
                row_evidence[matched["id"]] = dict(
                    band=[max(0, (orow.bbox[1]-pad)/height), min(1, (orow.bbox[3]+pad)/height)],
                    photo=orow.source_photo_id, original=original, disputes=disputes)
        for ocr_attr, vis_key, label in (
            ("item_name_raw", "item_name", "item_name"),
            ("hsn_code_raw", "hsn_code", "hsn_code"),
            ("invoice_quantity_raw", "invoice_quantity", "invoice_quantity"),
            ("paid_quantity_raw", "paid_quantity", "paid_quantity"),
            ("bonus_quantity_raw", "bonus_quantity", "bonus_quantity"),
            ("batch_number_raw", "batch_number", "batch_number"),
            ("expiry_date_raw", "expiry_date", "expiry_date"),
            ("mrp_raw", "mrp", "mrp"),
            ("ptr_raw", "ptr", "ptr"),
            ("net_amount_raw", "net_amount", "net_amount"),
        ):
            o_val = (getattr(orow, ocr_attr, None) or "").strip()
            v_val = str(matched.get(vis_key) or "").strip()
            if label == "item_name" and orow.name_fragment and o_val and v_val:
                # Cell-only rows may wrap or contain a neighbouring pack/HSN.
                # Compare the complete first word only, never infer a full name.
                o_val, v_val = o_val.split()[0], v_val.split()[0]
            if label == "hsn_code" and not re.fullmatch(r"\d{4}|\d{6}|\d{8}", o_val):
                continue
            # A merged band such as "08/2028 0.00 249.50" is not a competing price.
            if label in {"invoice_quantity", "paid_quantity", "bonus_quantity", "mrp", "ptr", "net_amount"}:
                if to_decimal(o_val) is None or "%" in o_val:
                    continue
            if o_val and v_val and not _ocr_equal(label, o_val, v_val):
                disputes[label] = o_val
                item_label = matched.get("item_name") or f"Row {orow.row_number}"
                row_conflicts.append((matched["id"], label,
                                      f"{item_label} (p.{orow.source_page}) · OCR '{o_val}' differs from the current value '{v_val}'."))

    evidence_count = 0
    conflicts: list[tuple[str, str]] = []
    with db.get_conn(write=True) as conn:
        latest = conn.execute("SELECT updated_at,status FROM invoice_groups WHERE id=?", (group_id,)).fetchone()
        if not latest or latest["updated_at"] != group["updated_at"] or latest["status"] in ("processing", "cancelled"):
            raise HTTPException(409, "Invoice changed during verification. Retry with the current pages.")
        for field_name, (rec, photo_path) in all_reconciled.items():
            existing = conn.execute(
                "SELECT * FROM critical_field_evidence WHERE group_id = ? AND field_name = ? AND item_id IS NULL",
                (group_id, field_name),
            ).fetchone()
            ev_id = existing["id"] if existing else db.new_id("cfe")
            crop_path_str: str | None = None
            if rec.get("source_bbox") and photo_path and Path(photo_path).is_file():
                try:
                    crop_path_str = str(critical_fields.save_field_crop(photo_path, rec["source_bbox"], db.new_id("crop")))
                    conn.new_crops.append(crop_path_str)
                except Exception:
                    crop_path_str = None
            if existing and existing["crop_path"]:
                conn.retired_crops.append(existing["crop_path"])
            # Keep operator correction as authoritative raw_value if already manually corrected.
            corrected = existing and existing["corrected_at"]
            final_raw = existing["corrected_value"] if corrected else rec["raw_value"]
            if corrected:
                rec["normalized_value"] = existing["normalized_value"]
                rec["vision_value"] = existing["vision_value"] or rec["vision_value"]
                rec["ocr_value"] = existing["ocr_value"] or rec["ocr_value"]
                rec["ambiguity_reason"] = None if existing["confirmed"] else existing["ambiguity_reason"]
            final_status = "verified" if (existing and existing["confirmed"]) else rec["status"]
            conn.execute(
                """
                INSERT OR REPLACE INTO critical_field_evidence
                (id, group_id, item_id, field_name, raw_value, normalized_value, ocr_value, vision_value,
                 corrected_value, corrected_by, corrected_at, confidence, status, ambiguity_reason,
                 source_page, source_photo_id, source_bbox_json, crop_path, confirmed, confirmed_by, confirmed_at, updated_at)
                VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_id, group_id, field_name,
                    final_raw, rec["normalized_value"], rec["ocr_value"], rec["vision_value"],
                    existing["corrected_value"] if existing else None,
                    existing["corrected_by"] if existing else None,
                    existing["corrected_at"] if existing else None,
                    rec["confidence"], final_status, rec["ambiguity_reason"],
                    rec["source_page"], rec["source_photo_id"],
                    db.json_dumps(rec["source_bbox"]) if rec.get("source_bbox") else None,
                    crop_path_str,
                    existing["confirmed"] if existing else 0,
                    existing["confirmed_by"] if existing else None,
                    existing["confirmed_at"] if existing else None,
                    now,
                ),
            )
            evidence_count += 1
            if rec.get("ocr_value") and rec.get("vision_value") and rec["ocr_value"] != rec["vision_value"] and not (existing and existing["confirmed"]):
                # Do not block approval with OCR_AI_CONFLICT when Tesseract produced a checksum-invalid GSTIN
                # while Vision's GSTIN passed Indian GSTIN mod-36 checksum verification.
                skip_invalid_gstin_noise = False
                if field_name in ("supplier_gstin", "buyer_gstin"):
                    ocr_ok, _ = critical_fields.validate_gstin_checksum(rec["ocr_value"])
                    vis_ok, _ = critical_fields.validate_gstin_checksum(rec["vision_value"])
                    if vis_ok and not ocr_ok:
                        skip_invalid_gstin_noise = True
                if not skip_invalid_gstin_noise:
                    conflicts.append((field_name, rec["ambiguity_reason"] or f"OCR '{rec['ocr_value']}' differs from AI '{rec['vision_value']}'."))

        # A missing engine or incomplete scan must not erase earlier findings.
        if pages_scanned == len(pages):
            conn.execute("DELETE FROM validation_issues WHERE group_id=? AND code='OCR_RECHECK'", (group_id,))
            conn.execute(
                "DELETE FROM validation_issues WHERE group_id = ? AND code IN ('OCR_AI_CONFLICT', 'OCR_ROW_CONFLICT', 'OCR_EXTRA_ROW_CANDIDATE')",
                (group_id,),
            )
        else:
            previous = {(r["code"], r["item_id"], r["field"], r["message"]) for r in conn.execute(
                "SELECT * FROM validation_issues WHERE group_id=? AND code LIKE 'OCR_%'", (group_id,))}
            conflicts = [(key, msg) for key, msg in conflicts if ("OCR_AI_CONFLICT", None, key, f"{key}: {msg}") not in previous]
            row_conflicts = [(iid, key, msg) for iid, key, msg in row_conflicts if ("OCR_ROW_CONFLICT", iid, key, f"{key}: {msg}") not in previous]
            extra_candidates = [(num, msg) for num, msg in extra_candidates if ("OCR_EXTRA_ROW_CANDIDATE", None, "item_name", msg) not in previous]

        for field_name, msg in conflicts:
            conn.execute(
                """
                INSERT INTO validation_issues
                (id, group_id, item_id, code, severity, category, field, message, acknowledged, created_at)
                VALUES (?, ?, NULL, 'OCR_AI_CONFLICT', 'review', 'invoice', ?, ?, 0, ?)
                """,
                (db.new_id("iss"), group_id, field_name, f"{field_name}: {msg}", now),
            )
        for item_id, label, msg in row_conflicts:
            conn.execute(
                """
                INSERT INTO validation_issues
                (id, group_id, item_id, code, severity, category, field, message, acknowledged, created_at)
                VALUES (?, ?, ?, 'OCR_ROW_CONFLICT', 'review', 'medicine', ?, ?, 0, ?)
                """,
                (db.new_id("iss"), group_id, item_id, label, f"{label}: {msg}", now),
            )
        for _pnum, msg in extra_candidates:
            conn.execute(
                """
                INSERT INTO validation_issues
                (id, group_id, item_id, code, severity, category, field, message, acknowledged, created_at)
                VALUES (?, ?, NULL, 'OCR_EXTRA_ROW_CANDIDATE', 'review', 'medicine', 'item_name', ?, 0, ?)
                """,
                (db.new_id("iss"), group_id, msg, now),
            )

        if pages_scanned:
            changed = bool(conflicts or row_conflicts or extra_candidates)
            conn.execute("""UPDATE invoice_groups SET updated_at=?,
                         status=CASE WHEN ? THEN ? ELSE status END WHERE id=?""",
                         (now, changed, open_issue_status(conn, group_id), group_id))
        # Keep raw & normalized invoice_number/GSTIN columns in sync without altering printed punctuation.
        inv_raw = (header.get("invoice_number") or "").strip() or None
        if inv_raw:
            conn.execute(
                "UPDATE invoice_headers SET invoice_number_raw = COALESCE(invoice_number_raw, ?), invoice_number_normalized = ? WHERE group_id = ?",
                (inv_raw, critical_fields.normalize_identifier_for_search(inv_raw), group_id),
            )

        primary_engine = (
            "paddleocr-js"
            if bypassed_server_ocr == pages_scanned and pages_scanned > 0
            else ("mixed" if bypassed_server_ocr > 0 else (next(iter(engines_used.values()), "none")))
        )
        summary = {
            "engine": primary_engine,
            "engines_used": engines_used,
            "bypassed_server_ocr": bypassed_server_ocr,
            "pages_scanned": pages_scanned,
            "total_pages": len(pages),
            "evidence_count": evidence_count,
            "ocr_rows": total_ocr_rows,
            "row_evidence": row_evidence,
            "conflicts": len(conflicts),
            "row_conflicts": len(row_conflicts),
            "extra_row_candidates": len(extra_candidates),
        }
        conn.execute("INSERT OR REPLACE INTO ocr_runs VALUES (?,?)", (group_id, db.json_dumps(summary)))
    return summary


def extract_group(group_id: str) -> dict[str, Any]:
    _run_extraction(group_id=group_id)
    _maybe_escalate_groups(None, group_id, None, None)
    try:
        run_ocr_stage_for_group(group_id)
    except Exception as exc:
        logger.warning("Automatic OCR stage failed for group %s: %s", group_id, exc)
    return db.get_group_detail(group_id) or {}


def extract_session(session_id: str, *, ai_client: Any = None, ai_cfg: dict[str, Any] | None = None, ocr_engine: Any = None) -> dict[str, Any]:
    _run_extraction(session_id=session_id, ai_client=ai_client, ai_cfg=ai_cfg)
    _maybe_escalate_groups(session_id, None, ai_client, ai_cfg)
    with db.get_conn() as conn:
        gids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM invoice_groups WHERE session_id = ? AND is_non_invoice = 0 AND status NOT IN ('cancelled','approved','exported')",
                (session_id,),
            ).fetchall()
        ]
    for gid in gids:
        try:
            run_ocr_stage_for_group(gid, ocr_engine=ocr_engine)
            if ai_client is not None and ai_cfg and ai_cfg.get("extraction_mode") == "grid":
                from backend.row_reread import check_rows
                check_rows(gid, ai_client, ai_cfg)
        except Exception as exc:
            logger.warning("Automatic OCR stage failed for group %s: %s", gid, exc)
    return db.get_session_detail(session_id) or {}


def recover_interrupted_work() -> None:
    """Called once at startup in the single-worker deployment."""
    with db.get_conn(write=True) as conn:
        conn.execute("""UPDATE scan_sessions SET status='failed', updated_at=?
                        WHERE status='classifying' OR (status='processing' AND NOT EXISTS
                        (SELECT 1 FROM invoice_groups g WHERE g.session_id=scan_sessions.id))""", (db.utc_now(),))
        interrupted = conn.execute("SELECT DISTINCT group_id FROM extraction_batches WHERE status='running'").fetchall()
        conn.execute("""UPDATE extraction_batches SET status='failed', finished_at=?, error_message='Interrupted by restart. Retry this batch.'
                        WHERE status='running'""", (db.utc_now(),))
        for row in interrupted:
            _validate_in_conn(conn, row["group_id"])


def _extract_batch(job: dict[str, Any], client: Any, cfg: dict[str, Any]) -> tuple[MedicineBatchResponse, dict[str, Any]]:
    active_pairs = job["pages"]
    supplier_ctx = job["context"]
    group_id, batch_id = job["group_id"], job["id"]
    page_desc = ", ".join(f"Image {idx} = invoice page {pnum}" for idx, (pnum, _) in enumerate(active_pairs, start=1))
    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"{supplier_ctx}Extract invoice header (only if visible) and ALL medicine rows visible in these "
                f"{len(active_pairs)} page image(s). {page_desc}. "
                "Set source_page to the exact invoice page number listed above where each row begins. "
                "Do not duplicate rows or invent missing data."
            ),
        }
    ]
    for _, p in active_pairs:
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": image_file_to_data_url(p["enhanced_path"])},
            }
        )

    parsed, meta = call_json_completion(
        client, cfg, system_prompt=MEDICINE_EXTRACTION_SYSTEM_PROMPT, user_content=user_content,
        schema_cls=MedicineBatchResponse, stage_label=f"group {group_id} batch {batch_id}",
    )
    if len(active_pairs) == 1:
        verify_discount_page(parsed, active_pairs[0][1]["enhanced_path"], meta)
    else:
        # Keep the invoice-wide header separate from page subtotals. Each
        # subset shares only its own rows with the provider response model.
        for number, photo in active_pairs:
            subset = [item for item in parsed.items if item.source_page == number]
            page = parsed.model_copy(update={"items": subset, "header": parsed.header.model_copy()})
            page_meta = {}
            verify_discount_page(page, photo["enhanced_path"], page_meta)
            if page_meta.get("checked_page"):
                meta.setdefault("checked_photos", []).append(photo["id"])
    return parsed, meta


def _save_batch(conn: Any, job: dict[str, Any], parsed: MedicineBatchResponse, meta: dict[str, Any]) -> None:
    active_pairs = job["pages"]
    group_id, batch_id = job["group_id"], job["id"]
    page_to_photo_id = {pnum: p["id"] for pnum, p in active_pairs}
    default_page = active_pairs[0][0]
    now = db.utc_now()

    checked_ids = [active_pairs[0][1]["id"]] if meta.get("checked_page") else meta.get("checked_photos", [])
    for photo_id in checked_ids:
        record = conn.execute("SELECT preprocess_notes_json FROM uploaded_photos WHERE id=?", (photo_id,)).fetchone()
        notes = db.json_loads(record[0], [])
        note = "Sale quantities and net amounts cross-checked against the printed discount table."
        if note not in notes:
            conn.execute("UPDATE uploaded_photos SET preprocess_notes_json=? WHERE id=?", (db.json_dumps([*notes, note]), photo_id))
    # Persist batch warnings with their first photo, including zero-row responses.
    if parsed.warnings:
        photo = active_pairs[0][1]
        identity = db.json_loads(photo["identity_json"], {})
        identity.setdefault("warnings", []).extend(parsed.warnings)
        conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?", (db.json_dumps(identity), photo["id"]))

    # Atomically replace previous items from THIS batch (never append duplicates on retry!).
    conn.execute("DELETE FROM medicine_items WHERE batch_id = ? AND manually_edited = 0", (batch_id,))

    # Merge non-empty header fields without overwriting existing conflicting values.
    hrow = conn.execute("SELECT * FROM invoice_headers WHERE group_id = ?", (group_id,)).fetchone()
    current_header = dict(hrow) if hrow else {}
    extracted_header = parsed.header.model_dump()
    # Only initial per-photo reads can supersede a page subtotal. A batch
    # retry must never replace an operator's corrected header.
    cur_tax_dec = to_decimal(current_header.get("taxable_total"))
    new_tax_dec = to_decimal(extracted_header.get("taxable_total"))
    higher_full_total = bool(
        parsed.header.invoice_total
        and new_tax_dec is not None
        and cur_tax_dec is not None
        and new_tax_dec > cur_tax_dec
    )
    final_summary = (
        isinstance(parsed, SinglePageResponse) and default_page > 1
        and parsed.header.invoice_total and (
            parsed.doc_type == "totals"
            or (parsed.page_number and parsed.page_number == parsed.total_pages)
            or higher_full_total
        )
    )
    updates: dict[str, Any] = {}
    for field in HEADER_FIELDS:
        new_val = extracted_header.get(field)
        if new_val and ((final_summary and field in HEADER_AMOUNTS) or not (current_header.get(field) or "").strip()):
            updates[field] = new_val
    if updates:
        set_clause = ", ".join(f"{k} = ?" for k in updates) + ", updated_at = ?"
        conn.execute(
            f"UPDATE invoice_headers SET {set_clause} WHERE group_id = ?",
            [*updates.values(), now, group_id],
        )

    for field, normalize in (("supplier_gstin", norm_gstin), ("invoice_number", norm_invoice_no)):
        known, found = normalize(current_header.get(field)), normalize(extracted_header.get(field))
        if known and found and known != found:
            if isinstance(parsed, SinglePageResponse):
                # Keep all pages of a multi-page invoice intact when one page misreads a digit; flag for review.
                conn.execute(
                    """INSERT INTO validation_issues
                       (id, group_id, item_id, code, severity, category, field, message, acknowledged, created_at)
                       VALUES (?, ?, NULL, 'OCR_AI_CONFLICT', 'review', 'invoice', ?, ?, 0, ?)""",
                    (
                        db.new_id("iss"),
                        group_id,
                        field,
                        f"Page {default_page} read {field} as '{extracted_header.get(field)}' vs '{current_header.get(field)}'. Verify page assignment.",
                        now,
                    ),
                )
            else:
                raise AIExtractionError(f"Extracted {field} conflicts with this invoice. Check page assignment.")

    if "supplier_gstin" in updates:
        supplier = _find_matching_supplier(conn, updates["supplier_gstin"])
        if supplier:
            conn.execute("UPDATE invoice_groups SET supplier_id=?, template_id=COALESCE(?, template_id) WHERE id=?",
                         (supplier["id"], supplier.get("default_template_id"), group_id))

    from decimal import Decimal
    import re as _re

    def _is_section_subtotal(it_data: dict[str, Any], saved: list[dict[str, Any]]) -> bool:
        # Exclude unambiguous section subtotals (blank batch/exp/mfg/prices + monetary total)
        # that repeat the preceding row's serial/name or sum 2+ preceding rows.
        identity_fields = ("batch_number", "expiry_date", "manufacturing_date", "manufacturer_name", "mrp", "ptr", "billing_rate")
        if any(str(it_data.get(k) or "").strip() for k in identity_fields):
            return False
        tv = to_decimal(it_data.get("taxable_value"))
        nv = to_decimal(it_data.get("net_amount"))
        if tv is None and nv is None:
            return False
        if not saved:
            return False
        prev = saved[-1]
        same_serial = it_data.get("row_number") is not None and it_data.get("row_number") == prev.get("row_number")
        cur_name = _norm_compare(it_data.get("item_name"))
        prev_name = _norm_compare(prev.get("item_name"))
        same_name = bool(cur_name and cur_name == prev_name)
        if same_serial or same_name:
            return True
        if tv is not None and len(saved) >= 2:
            running = Decimal("0")
            for prior in reversed(saved):
                ptv = to_decimal(prior.get("taxable_value"))
                if ptv is None:
                    break
                running += ptv
                if running == tv:
                    return True
        return False

    from_grid = "table_headers" in meta["raw_json"]
    taxable_total_dec = to_decimal(updates.get("taxable_total") or current_header.get("taxable_total"))
    saved_items_data: list[dict[str, Any]] = []
    filtered_items: list[tuple[int, Any, dict[str, Any]]] = []
    for idx, item in enumerate(parsed.items, start=1):
        item_data = item.model_dump()
        if not from_grid and _is_section_subtotal(item_data, saved_items_data):
            continue
        # When a page has no product-code column, Gemini sometimes puts an 8-digit HSN into material_code.
        mat_code = str(item_data.get("material_code") or "").strip()
        hsn_code = str(item_data.get("hsn_code") or "").strip()
        if not from_grid and mat_code and not hsn_code and _re.fullmatch(r"(?:21|29|30|33|34|38|39)\d{6}", mat_code):
            item_data["hsn_code"] = mat_code
            item_data["material_code"] = None
        saved_items_data.append(item_data)
        filtered_items.append((idx, item, item_data))

    tv_list = [to_decimal(d.get("taxable_value")) for _, _, d in filtered_items]
    taxable_sum_matches = (
        taxable_total_dec is not None
        and bool(tv_list)
        and all(v is not None and v > 0 for v in tv_list)
        and abs(sum((v for v in tv_list if v is not None), Decimal("0")) - taxable_total_dec) <= Decimal("0.05")
    )

    for out_idx, (idx, item, item_data) in enumerate(filtered_items, start=1):
        if item.source_page not in page_to_photo_id and len(active_pairs) > 1:
            raise AIExtractionError("Missing or invalid row source page. Retry extraction.")
        src_page = item.source_page if item.source_page in page_to_photo_id else default_page
        src_photo_id = page_to_photo_id.get(src_page, active_pairs[0][1]["id"])
        # Some invoices place "Net Rate" immediately between blank Discount and Taxable Amount columns.
        # If Qty × Billing Rate already equals Taxable Value exactly (no discount), a discount_amount equal
        # to the unit billing_rate is provably that misplaced Net Rate rather than a real discount.
        d_qty = to_decimal(item_data.get("paid_quantity") or item_data.get("invoice_quantity"))
        d_rate = to_decimal(item_data.get("billing_rate"))
        d_tax = to_decimal(item_data.get("taxable_value"))
        d_pct = to_decimal(item_data.get("discount_percent"))
        d_amt = to_decimal(item_data.get("discount_amount"))
        if (
            not from_grid and d_qty and d_rate and d_tax and d_amt
            and d_pct in (None, Decimal("0"))
            and abs(d_qty * d_rate - d_tax) <= Decimal("0.05")
            and abs(d_amt - d_rate) <= Decimal("0.01")
        ):
            item_data["discount_amount"] = None
        # Invoices like Zuventus print Taxable Value + CGST + SGST with no separate Net column.
        # Copy mathematically verified taxable_value into net_amount when Gemini omits it.
        if not from_grid and not (item_data.get("net_amount") or "").strip() and item_data.get("taxable_value"):
            tv = to_decimal(item_data["taxable_value"])
            rate = to_decimal(item_data.get("billing_rate") or item_data.get("purchase_rate"))
            qty = to_decimal(item_data.get("paid_quantity") or item_data.get("invoice_quantity"))
            disc = to_decimal(item_data.get("discount_amount")) or Decimal("0")
            math_ok = (
                tv is not None and tv > 0 and rate is not None and qty is not None
                and abs(rate * qty - disc - tv) <= Decimal("0.05")
            )
            if math_ok or taxable_sum_matches:
                item_data["net_amount"] = item_data["taxable_value"]
        item_id = db.new_id("itm")
        cols = [
            "id", "group_id", "batch_id", "source_photo_id", "source_page", "row_number", "item_order",
            *ITEM_FIELDS,
            "confidence_json", "row_warnings_json", "row_status", "is_duplicate_flag", "manually_edited", "updated_at",
        ]
        vals = [
            item_id, group_id, batch_id, src_photo_id, src_page, item.row_number or out_idx, out_idx,
            *(item_data.get(f) for f in ITEM_FIELDS),
            db.json_dumps(item.confidence), db.json_dumps(item.warnings), "review", 0, 0, now,
        ]
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO medicine_items ({', '.join(cols)}) VALUES ({placeholders})", vals)

    conn.execute(
        """
        UPDATE extraction_batches
        SET status = 'succeeded', provider = ?, model = ?,
            prompt_tokens = ?, completion_tokens = ?, error_message = NULL,
            raw_response_json = ?, finished_at = ?
        WHERE id = ?
        """,
        (
            meta["provider"],
            meta["model"],
            meta["prompt_tokens"],
            meta["completion_tokens"],
            db.json_dumps(meta["raw_json"]),
            now,
            batch_id,
        ),
    )


def recompute_group_validation(group_id: str) -> dict[str, Any] | None:
    with db.get_conn(write=True) as conn:
        _validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id)


def open_issue_status(conn, group_id):
    row = conn.execute("""SELECT COUNT(*), MAX(severity='error') FROM validation_issues
                          WHERE group_id=? AND acknowledged=0""", (group_id,)).fetchone()
    return "error" if row[1] else "review" if row[0] else "verified"


def _validate_in_conn(conn: Any, group_id: str) -> None:
    grow = conn.execute("SELECT * FROM invoice_groups WHERE id = ?", (group_id,)).fetchone()
    if not grow or grow["status"] == "cancelled":
        return
    group = dict(grow)
    group["is_non_invoice"] = bool(group.get("is_non_invoice"))
    hrow = conn.execute("SELECT * FROM invoice_headers WHERE group_id = ?", (group_id,)).fetchone()
    header = db.serialize_header(hrow)
    pages = [
        dict(r, identity=db.json_loads(r["identity_json"], {}))
        for r in conn.execute(
            """
            SELECT ip.page_order, ip.printed_page_number, ip.printed_total_pages, ip.role, p.*
            FROM invoice_pages ip
            JOIN uploaded_photos p ON p.id = ip.photo_id
            WHERE ip.group_id = ?
            ORDER BY ip.page_order ASC
            """,
            (group_id,),
        ).fetchall()
    ]
    batches = [
        dict(r, page_numbers=db.json_loads(r["page_numbers_json"], []))
        for r in conn.execute(
            "SELECT batch_index, status, page_numbers_json, error_message FROM extraction_batches WHERE group_id = ? ORDER BY batch_index ASC",
            (group_id,),
        ).fetchall()
    ]
    items = [
        db.serialize_item(r)
        for r in conn.execute(
            "SELECT * FROM medicine_items WHERE group_id = ? ORDER BY COALESCE(source_page, 9999) ASC, item_order ASC, row_number ASC",
            (group_id,),
        ).fetchall()
    ]

    # Check for duplicate invoice in historical groups (same supplier GSTIN + invoice number).
    existing_match = None
    key = db.invoice_key(header.get("supplier_gstin"), header.get("invoice_number"))
    if hrow and key != hrow["invoice_key"]:
        conn.execute("UPDATE invoice_headers SET invoice_key=? WHERE group_id=?", (key, group_id))
    if key:
        match = conn.execute("""
            SELECT h.group_id FROM invoice_headers h JOIN invoice_groups g ON g.id=h.group_id
            WHERE h.invoice_key=? AND h.group_id!=? AND g.status!='cancelled' LIMIT 1
        """, (key, group_id)).fetchone()
        if match:
            existing_match = match["group_id"]

    template_id = group.get("template_id") or _default_template_id(conn)
    template = conn.execute("SELECT mapping_json FROM csv_templates WHERE id=?", (template_id,)).fetchone()
    status, issues, missing_pages = validate_group(
        group=group,
        header=header,
        pages=pages,
        batches=batches,
        items=items,
        existing_invoice_match=existing_match,
        export_mapping=db.json_loads(template["mapping_json"], {}) if template else {},
    )

    # Reuse stable issue IDs so operators can acknowledge issues after revalidation.
    prev_ack = {
        (r["code"], r["item_id"], r["message"]): (r["id"], r["acknowledged"], r["acknowledged_by"], r["acknowledged_at"])
        for r in conn.execute(
            "SELECT id, code, item_id, message, acknowledged, acknowledged_by, acknowledged_at FROM validation_issues WHERE group_id = ?",
            (group_id,),
        ).fetchall()
    }

    # OCR results are produced separately and cannot be reconstructed by validate_group.
    conn.execute("DELETE FROM validation_issues WHERE group_id = ? AND code NOT LIKE 'OCR_%'", (group_id,))
    conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL
                    WHERE group_id=? AND code='OCR_AI_CONFLICT' AND acknowledged=1""", (group_id,))
    if status == "verified" and conn.execute(
        "SELECT 1 FROM validation_issues WHERE group_id=? AND acknowledged=0", (group_id,)
    ).fetchone():
        status = "review"
    now = db.utc_now()
    for iss in issues:
        ack_key = (iss["code"], iss.get("item_id"), iss["message"])
        previous_id, ack, ack_by, ack_at = prev_ack.pop(ack_key, (None, 0, None, None))
        if iss["code"] in CORRECTION_REQUIRED:
            ack, ack_by, ack_at = 0, None, None
        conn.execute(
            """
            INSERT INTO validation_issues
            (id, group_id, item_id, code, severity, category, field, message, acknowledged, acknowledged_by, acknowledged_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                previous_id or db.new_id("iss"),
                group_id,
                iss.get("item_id"),
                iss["code"],
                iss["severity"],
                iss["category"],
                iss.get("field"),
                iss["message"],
                ack,
                ack_by,
                ack_at,
                now,
            ),
        )

    if not group["is_non_invoice"]:
        conn.executemany(
            "UPDATE medicine_items SET row_status=?, is_duplicate_flag=?, duplicate_of_item_id=? WHERE id=?",
            [(it["row_status"], int(it["is_duplicate_flag"]), it.get("duplicate_of_item_id"), it["id"]) for it in items],
        )

    if status != "pending" and not group["is_non_invoice"]:
        status = open_issue_status(conn, group_id)
    dup_warning = f"Duplicate invoice matches group {existing_match}" if existing_match else None
    conn.execute(
        """
        UPDATE invoice_groups
        SET status = ?, missing_pages_json = ?, duplicate_invoice_warning = ?, updated_at = ?
        WHERE id = ?
        """,
        (status, db.json_dumps(missing_pages), dup_warning, now, group_id),
    )
    _refresh_session_status_in_conn(conn, group["session_id"])


def _refresh_session_status_in_conn(conn: Any, session_id: str) -> None:
    batch_statuses = [
        r["status"]
        for r in conn.execute(
            """
            SELECT b.status FROM extraction_batches b
            JOIN invoice_groups g ON g.id = b.group_id
            WHERE g.session_id = ? AND g.is_non_invoice = 0
            """,
            (session_id,),
        ).fetchall()
    ]
    if any(s == "running" for s in batch_statuses):
        status = "processing"
    elif "cancelled" in batch_statuses and not any(s in ("pending", "failed") for s in batch_statuses):
        status = "cancelled"
    elif any(s == "failed" for s in batch_statuses):
        status = "partial"
    elif "pending" in batch_statuses:
        status = "grouped"
    else:
        status = "completed"
    conn.execute("UPDATE scan_sessions SET status = ?, updated_at = ? WHERE id = ?", (status, db.utc_now(), session_id))


# --- Operator Manual Group Operations ---

def require_editable(conn: Any, group_id: str):
    group = conn.execute("SELECT * FROM invoice_groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        raise HTTPException(404, "Invoice group not found.")
    if group["status"] in ("processing", "cancelled") or conn.execute(
        "SELECT 1 FROM extraction_batches WHERE group_id=? AND status='running'", (group_id,)
    ).fetchone():
        raise HTTPException(409, "Cannot edit a processing or cancelled group.")
    return group


def apply_layout(group_id, photo_id, decision, user, *, user_role: str = "operator"):
    """Remap a saved positional grid without a provider call or overwriting manual rows."""
    from backend import column_mapper as mapper
    from backend.critical_fields import validate_gstin_checksum
    from backend.schemas import TableGridResponse

    if decision.remember and user_role != "admin":
        raise HTTPException(403, "Only admins can save shared column layouts.")
    keys = decision.keys
    if mapper.ambiguous(keys) or any(k not in mapper.CHOICES for k in keys) or "item_name" not in keys:
        raise HTTPException(422, "Map one product description and use each field only once.")
    with db.get_conn(write=True) as conn:
        group = require_editable(conn, group_id)
        if group["updated_at"] != decision.updated_at or group["status"] in ("approved", "exported"):
            raise HTTPException(409, "Invoice changed or already approved. Reload before mapping.")
        if conn.execute("SELECT 1 FROM scan_jobs WHERE session_id=? AND status='running'", (group["session_id"],)).fetchone():
            raise HTTPException(409, "Wait for extraction to finish.")
        page = conn.execute("""SELECT p.identity_json, ip.page_order FROM uploaded_photos p
            JOIN invoice_pages ip ON ip.photo_id=p.id WHERE ip.group_id=? AND ip.role='invoice_page'
            AND p.id=? AND p.is_duplicate_of IS NULL""", (group_id, photo_id)).fetchone()
        batch = next((b for b in conn.execute("SELECT * FROM extraction_batches WHERE group_id=? AND status='succeeded'",
                                             (group_id,)) if db.json_loads(b["photo_ids_json"]) == [photo_id]), None)
        if not page or not batch or not batch["raw_response_json"]:
            raise HTTPException(409, "No saved table for this page.")
        identity = db.json_loads(page["identity_json"])
        layout = identity.get("layout")
        payload = db.json_loads(batch["raw_response_json"])
        if not layout or layout["fingerprint"] != decision.fingerprint or "table_headers" not in payload:
            raise HTTPException(409, "Table changed. Reload this scan.")
        grid = TableGridResponse.model_validate(payload)
        if mapper.fingerprint(grid.table_headers) != decision.fingerprint or len(grid.table_headers) != len(keys):
            raise HTTPException(409, "Select all columns on the current table.")
        try:
            parsed = mapper.convert(grid, keys)
        except ValueError as exc:
            raise HTTPException(422, "This mapping does not describe the printed products.") from exc
        earlier = [dict(r) for r in conn.execute(
            "SELECT * FROM medicine_items WHERE group_id=? AND source_page<? ORDER BY source_page, item_order",
            (group_id, page["page_order"]))]
        skipped = mapper.exclude_section_totals(parsed, grid, keys, earlier)
        if skipped != layout.get("section_totals", []):
            raise HTTPException(409, "This mapping changes the set of product rows. Review the source before rescanning.")
        if not parsed.items or not any(row.item_name for row in parsed.items):
            raise HTTPException(422, "Check the description column.")
        if keys != layout["keys"]:
            existing = conn.execute("SELECT * FROM medicine_items WHERE batch_id=?", (batch["id"],)).fetchall()
            if (len(existing) != len(parsed.items) or any(it["manually_edited"] for it in existing)
                    or conn.execute("SELECT 1 FROM medicine_items WHERE group_id=? AND manually_edited=1", (group_id,)).fetchone()):
                raise HTTPException(409, "Keep manual changes. Apply a different mapping to a new scan.")
            # Updating only row fields preserves page order, IDs, header edits and audit data.
            for it, row in zip(sorted(existing, key=lambda r: r["item_order"]), parsed.items):
                conn.execute(f"""UPDATE medicine_items SET {', '.join(k+'=?' for k in ITEM_FIELDS)},
                    row_number=?,row_warnings_json=?,updated_at=? WHERE id=?""",
                    [*(getattr(row, k) for k in ITEM_FIELDS), row.row_number or it["item_order"],
                     db.json_dumps(row.warnings), db.utc_now(), it["id"]])
            conn.execute("DELETE FROM validation_issues WHERE group_id=? AND code IN ('OCR_ROW_CONFLICT','OCR_EXTRA_ROW_CANDIDATE')",
                         (group_id,))
            conn.execute("""INSERT INTO validation_issues
                (id,group_id,code,severity,category,message,acknowledged,created_at)
                VALUES (?,?,'OCR_RECHECK','review','invoice','Columns changed. Check the new rows against the photo.',0,?)""",
                         (db.new_id("iss"), group_id, db.utc_now()))
        if decision.remember:
            gstin = norm_gstin(conn.execute("SELECT supplier_gstin FROM invoice_headers WHERE group_id=?", (group_id,)).fetchone()[0])
            if not validate_gstin_checksum(gstin)[0] or gstin != norm_gstin(grid.header.supplier_gstin):
                raise HTTPException(409, "A matching, valid supplier GSTIN is required to remember columns.")
            inferred = mapper.map_header_titles(grid.table_headers)
            saved_keys = [None if key == "ignore" and inferred[i] is None
                          and not any((r[i] or "").strip() for r in grid.rows) else key
                          for i, key in enumerate(keys)]
            conn.execute("""INSERT OR REPLACE INTO invoice_layouts
                (gstin,fingerprint,titles,mapping,confirmed_by,updated_at) VALUES(?,?,?,?,?,?)""",
                (gstin, decision.fingerprint, db.json_dumps(grid.table_headers), db.json_dumps(saved_keys), user, db.utc_now()))
        layout.update(keys=keys, unresolved=[], confirmed=True)
        conn.execute("UPDATE uploaded_photos SET identity_json=? WHERE id=?", (db.json_dumps(identity), photo_id))
        mapper.promote_group_quantities(conn, group_id)
        _validate_in_conn(conn, group_id)
    refresh_page_evidence(group_id)
    return db.get_group_detail(group_id)


def _completed_photos(conn: Any, group_id: str) -> set[str]:
    return {pid for row in conn.execute(
        "SELECT photo_ids_json FROM extraction_batches WHERE group_id=? AND status='succeeded'", (group_id,)
    ) for pid in db.json_loads(row["photo_ids_json"], [])}


def refresh_page_evidence(*gids):
    """Read the new page order after commit. Leave a review warning on failure."""
    for gid in set(gids):
        with db.get_conn() as conn:
            if not conn.execute("SELECT 1 FROM validation_issues WHERE group_id=? AND code='OCR_RECHECK'", (gid,)).fetchone():
                continue
        try:
            run_ocr_stage_for_group(gid)
        except Exception as exc:
            logger.warning("OCR recheck skipped for %s (%s)", gid, type(exc).__name__)


def _invalidate_evidence(conn, gid):
    conn.retired_crops.extend(r[0] for r in conn.execute(
        "SELECT crop_path FROM critical_field_evidence WHERE group_id=? AND crop_path IS NOT NULL", (gid,)))
    conn.execute("DELETE FROM ocr_runs WHERE group_id=?", (gid,))
    removed = conn.execute("DELETE FROM critical_field_evidence WHERE group_id=?", (gid,))
    old = conn.execute("DELETE FROM validation_issues WHERE group_id=? AND code LIKE 'OCR_%' AND code!='OCR_HEADER_REVIEW'", (gid,))
    has_items = conn.execute("SELECT 1 FROM medicine_items WHERE group_id=?", (gid,)).fetchone()
    if (removed.rowcount or old.rowcount or has_items) and conn.execute(
        "SELECT 1 FROM invoice_pages WHERE group_id=? AND role='invoice_page'", (gid,)
    ).fetchone():
        conn.execute("""INSERT INTO validation_issues
            (id,group_id,code,severity,category,message,acknowledged,created_at)
            VALUES (?,?,'OCR_RECHECK','review','invoice','Pages changed. Run OCR again or check the new pages manually.',0,?)""",
            (db.new_id("iss"), gid, db.utc_now()))


def _reindex_and_rebuild_batches(conn: Any, group_id: str, completed: set[str] | None = None) -> None:
    group = require_editable(conn, group_id)
    if completed is None:
        completed = _completed_photos(conn, group_id)
    rows = conn.execute(
        "SELECT id, photo_id, role FROM invoice_pages WHERE group_id = ? ORDER BY page_order ASC",
        (group_id,),
    ).fetchall()
    pages_meta = []
    for idx, r in enumerate(rows, start=1):
        conn.execute("UPDATE invoice_pages SET page_order = ? WHERE id = ?", (idx, r["id"]))
        pages_meta.append({"id": r["photo_id"], "page_order": idx, "role": r["role"], "done": r["photo_id"] in completed})
    _invalidate_evidence(conn, group_id)
    _create_batches_for_group(conn, group_id, [] if group["is_non_invoice"] else pages_meta)
    _validate_in_conn(conn, group_id)


def _move_pages(conn: Any, photo_ids: list[str], target_group_id: str, source_group_id: str | None = None,
                *, merge: bool = False) -> set[str]:
    target = require_editable(conn, target_group_id)
    completed = _completed_photos(conn, target_group_id)
    sources = set()
    if len(set(photo_ids)) != len(photo_ids):
        raise HTTPException(400, "Each photo must be selected once.")
    position = conn.execute("SELECT COALESCE(MAX(page_order),0) FROM invoice_pages WHERE group_id=?",
                            (target_group_id,)).fetchone()[0]
    for pid in photo_ids:
        row = conn.execute("SELECT group_id, role FROM invoice_pages WHERE photo_id=?", (pid,)).fetchone()
        if not row or (source_group_id and row["group_id"] != source_group_id):
            raise HTTPException(400, "Photo does not belong to the source group.")
        source = row["group_id"]
        if source == target_group_id:
            continue
        if source not in sources:
            src = require_editable(conn, source)
            if src["session_id"] != target["session_id"]:
                raise HTTPException(409, "Groups belong to different scan sessions.")
            completed.update(_completed_photos(conn, source))
            sources.add(source)
        position += 1
        role = "non_invoice" if target["is_non_invoice"] else row["role"]
        if role != "invoice_page" and conn.execute("SELECT 1 FROM medicine_items WHERE source_photo_id=?", (pid,)).fetchone():
            raise HTTPException(409, "This page has medicine rows. Review them before excluding the page.")
        conn.execute("UPDATE invoice_pages SET group_id=?, page_order=?, role=? WHERE photo_id=?",
                     (target_group_id, position, role, pid))
        conn.execute("""UPDATE medicine_items SET group_id=?, source_page=?, batch_id=NULL
                        WHERE source_photo_id=? AND group_id=?""", (target_group_id, position, pid, source))
    if merge:
        conn.execute("UPDATE medicine_items SET group_id=?, batch_id=NULL WHERE group_id=?", (target_group_id, source_group_id))
        _invalidate_evidence(conn, source_group_id)
        conn.execute("DELETE FROM invoice_groups WHERE id=?", (source_group_id,))
    else:
        for source in sources:
            _reindex_and_rebuild_batches(conn, source, completed)
    _reindex_and_rebuild_batches(conn, target_group_id, completed)
    return sources | {target_group_id}


def move_page_to_group(photo_id: str, target_group_id: str, source_group_id: str | None = None) -> dict[str, Any]:
    with db.get_conn(write=True) as conn:
        changed = _move_pages(conn, [photo_id], target_group_id, source_group_id)
    refresh_page_evidence(*changed)
    return db.get_group_detail(target_group_id) or {}


def split_group(source_group_id: str, photo_ids: list[str], label: str | None = None) -> dict[str, Any]:
    with db.get_conn(write=True) as conn:
        src = require_editable(conn, source_group_id)
        if not photo_ids:
            raise HTTPException(400, "Select at least one photo.")
        new_gid = db.new_id("grp")
        now = db.utc_now()
        conn.execute("""
            INSERT INTO invoice_groups
            (id, session_id, label, status, grouping_confidence, grouping_reason, template_id, is_non_invoice, missing_pages_json, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', 1.0, 'Manually split by operator.', ?, 0, '[]', ?, ?)
        """, (new_gid, src["session_id"], label or f"Split invoice from {src['label']}", src["template_id"], now, now))
        conn.execute("INSERT INTO invoice_headers (group_id, confidence_json, source_pages_json, updated_at) VALUES (?, '{}', '[]', ?)",
                     (new_gid, now))
        changed = _move_pages(conn, photo_ids, new_gid, source_group_id)
    refresh_page_evidence(*changed)
    return db.get_group_detail(new_gid) or {}


def merge_groups(source_group_id: str, target_group_id: str) -> dict[str, Any]:
    if source_group_id == target_group_id:
        raise ValueError("Cannot merge a group into itself.")
    with db.get_conn(write=True) as conn:
        src = require_editable(conn, source_group_id)
        tgt = require_editable(conn, target_group_id)
        if src["session_id"] != tgt["session_id"]:
            raise HTTPException(409, "Groups belong to different scan sessions.")
        if conn.execute("SELECT 1 FROM approval_records WHERE group_id=?", (source_group_id,)).fetchone():
            raise HTTPException(409, "Merging would delete an approval record.")
        photos = [r[0] for r in conn.execute("SELECT photo_id FROM invoice_pages WHERE group_id=? ORDER BY page_order", (source_group_id,))]
        changed = _move_pages(conn, photos, target_group_id, source_group_id, merge=True)
    refresh_page_evidence(*changed)
    return db.get_group_detail(target_group_id) or {}


def reorder_pages(group_id: str, photo_ids: list[str]) -> dict[str, Any]:
    with db.get_conn(write=True) as conn:
        require_editable(conn, group_id)
        existing = {r[0] for r in conn.execute("SELECT photo_id FROM invoice_pages WHERE group_id=?", (group_id,))}
        if set(photo_ids) != existing or len(photo_ids) != len(existing):
            raise HTTPException(400, "Include each photo from this invoice exactly once.")
        conn.executemany("UPDATE invoice_pages SET page_order=? WHERE group_id=? AND photo_id=?",
                         [(idx, group_id, pid) for idx, pid in enumerate(photo_ids, 1)])
        _reindex_and_rebuild_batches(conn, group_id)
    refresh_page_evidence(group_id)
    return db.get_group_detail(group_id) or {}
