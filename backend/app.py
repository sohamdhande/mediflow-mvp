from __future__ import annotations

import sqlite3
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from backend import alerts, config, csv_engine, db, pipeline
from backend.ai_client import AIExtractionError, call_json_completion, client_scope, ordered_jobs
from backend.auth import (
    authenticate_user,
    check_rate_limit,
    clear_login_failures,
    clear_session_cookie,
    create_session,
    destroy_session,
    get_session,
    load_users,
    record_login_failure,
    require_user,
    set_session_cookie,
    verify_same_origin,
)
from backend.grouping import norm_gstin
from backend.preprocess import normalize_image
from backend.schemas import (
    ApproveGroupRequest,
    CreateGroupRequest,
    MedicineItemPayload,
    MergeGroupsRequest,
    MovePageRequest,
    ReorderPagesRequest,
    SaveTemplateMappingRequest,
    SetPageRoleRequest,
    SplitGroupRequest,
    SupplierProfileRequest,
    UpdateHeaderRequest,
)

load_dotenv()

# Backward-compatible module constants/helpers used by existing tests.
ROOT = config.ROOT
FRONTEND = config.FRONTEND_DIR
MAX_INVOICE_PAGES = config.MAX_INVOICE_PAGES
IMAGES_PER_REQUEST = config.IMAGES_PER_REQUEST
MAX_FILE_BYTES = config.MAX_FILE_BYTES
MAX_TOTAL_UPLOAD_BYTES = config.MAX_TOTAL_UPLOAD_BYTES
ALLOWED_TYPES = config.ALLOWED_TYPES
_has_real_api_key = config.has_real_api_key


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    pipeline.recover_interrupted_work()
    alerts.send_telegram_alert("✅ MediFlow server started.", key="startup", cooldown=60)
    yield


app = FastAPI(title="MediFlow Purchase Scanner", version="0.2.0", lifespan=lifespan)


class LoginPayload(BaseModel):
    username: str
    password: str


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception as exc:
        alerts.send_telegram_alert(
            f"🚨 MediFlow error on {request.method} {request.url.path}\n{type(exc).__name__}",
            key=f"err:{request.url.path}:{type(exc).__name__}",
        )
        raise
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; "
        "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; "
        "font-src 'self' https://fonts.gstatic.com; "
        "script-src 'self' 'wasm-unsafe-eval'; "
        "worker-src 'self' blob:; "
        "connect-src 'self' blob: https://paddle-model-ecology.bj.bcebos.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    path = request.url.path
    if (
        path in ("/", "/login", "/static/app.js")
        or path.startswith("/api/")
        or path.startswith("/templates/")
    ):
        response.headers["Cache-Control"] = "no-store"
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip().lower()
    if proto == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# --- Public & Static Routes ---

@app.get("/login")
def login_page(request: Request) -> Response:
    if get_session(request):
        return RedirectResponse(url="/", status_code=302)
    return FileResponse(FRONTEND / "login.html")


@app.get("/")
def home(request: Request) -> Response:
    if not get_session(request):
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse(FRONTEND / "index.html")


@app.get("/static/styles.css")
def static_styles() -> FileResponse:
    return FileResponse(FRONTEND / "styles.css", media_type="text/css")


@app.get("/static/login.js")
def static_login_js() -> FileResponse:
    return FileResponse(FRONTEND / "login.js", media_type="application/javascript")


@app.get("/static/theme.js")
def static_theme_js() -> FileResponse:
    return FileResponse(FRONTEND / "theme.js", media_type="application/javascript")


@app.get("/static/icons/icon.svg")
def static_icon() -> FileResponse:
    return FileResponse(FRONTEND / "icons" / "icon.svg", media_type="image/svg+xml")


@app.get("/static/app.js")
def static_app_js(_user: dict[str, str] = Depends(require_user)) -> FileResponse:
    return FileResponse(FRONTEND / "app.js", media_type="application/javascript")


@app.get("/static/ocr-dist/{filepath:path}")
def static_ocr_dist(filepath: str, _user: dict[str, str] = Depends(require_user)) -> FileResponse:
    """Serve Vite-built PaddleOCR module worker and ONNX Runtime WebAssembly assets."""
    if not filepath or ".." in filepath or "\\" in filepath or filepath.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid OCR asset path.")
    base_dir = (FRONTEND / "ocr-dist").resolve()
    target = (base_dir / filepath).resolve()
    if not str(target).startswith(str(base_dir) + "/") or not target.is_file():
        raise HTTPException(status_code=404, detail="OCR asset not found.")
    suffix = target.suffix.lower()
    media = {
        ".js": "application/javascript",
        ".mjs": "application/javascript",
        ".wasm": "application/wasm",
        ".json": "application/json",
    }.get(suffix)
    if not media:
        raise HTTPException(status_code=403, detail="Disallowed OCR asset type.")
    headers = {"Cache-Control": "private, max-age=604800, immutable"} if suffix == ".wasm" else {}
    return FileResponse(target, media_type=media, headers=headers)


@app.get("/templates/{filename}")
def get_template_file(filename: str, _user: dict[str, str] = Depends(require_user)) -> FileResponse:
    if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Invalid template filename.")
    target = (config.TEMPLATES_DIR / filename).resolve()
    if target.parent != config.TEMPLATES_DIR.resolve() or not target.is_file():
        raise HTTPException(status_code=404, detail="Template not found.")
    return FileResponse(target, media_type="text/csv")


@app.get("/manifest.webmanifest")
def manifest() -> FileResponse:
    return FileResponse(FRONTEND / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker() -> FileResponse:
    return FileResponse(FRONTEND / "sw.js", media_type="application/javascript")


# --- Auth Endpoints ---

@app.post("/api/auth/login")
def login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
    verify_same_origin(request)
    if not load_users():
        raise HTTPException(
            status_code=503,
            detail="Authentication is not configured. Set AUTH_USERS_JSON in the backend .env file.",
        )
    username = payload.username.strip()
    check_rate_limit(request, username)
    user = authenticate_user(username, payload.password)
    if not user:
        record_login_failure(request, username)
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    clear_login_failures(request, username)
    sid = create_session(user)
    set_session_cookie(response, request, sid)
    return {"user": user}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict[str, str]:
    verify_same_origin(request)
    destroy_session(request)
    clear_session_cookie(response, request)
    return {"status": "signed_out"}


@app.get("/api/auth/me")
def me(user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    return {"user": user}


@app.get("/api/health")
def health(request: Request) -> dict[str, Any]:
    if not get_session(request):
        return {"status": "ok"}
    cfg = config.get_ai_settings()
    provider = str(cfg["provider"])
    valid_provider = provider in config.AI_PROVIDERS
    configured = valid_provider and config.has_real_api_key(cfg.get("api_key"))
    payload: dict[str, Any] = {
        "status": "ok",
        "version": "0.2.0",
        "ai_provider": provider,
        "ai_configured": configured,
        "model": cfg.get("model"),
        "max_photos": config.MAX_INVOICE_PAGES,
        "max_invoice_pages": config.MAX_INVOICE_PAGES,
        "max_session_photos": config.MAX_SESSION_PHOTOS,
        "images_per_request": config.IMAGES_PER_REQUEST,
        "ai_max_concurrency": config.AI_MAX_CONCURRENCY,
        "single_pass": cfg["single_pass"],
    }
    if not valid_provider:
        payload["error"] = str(cfg["missing_message"])
    return payload


# --- Scan Sessions & Multi-Invoice Pipeline Endpoints ---

@app.post("/api/sessions")
async def create_session_route(
    request: Request,
    files: list[UploadFile] = File(...),
    title: str | None = Form(default=None),
    auto_process: bool = Form(default=True),
    idempotency_key: str | None = Form(default=None),
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    if not 1 <= len(files) <= config.MAX_SESSION_PHOTOS:
        raise HTTPException(
            status_code=400,
            detail=f"Upload between 1 and {config.MAX_SESSION_PHOTOS} photos per session.",
        )

    prepared: list[tuple[str, str, bytes]] = []
    total_bytes = 0
    for idx, uploaded in enumerate(files, start=1):
        ctype = uploaded.content_type or ""
        fname = uploaded.filename or f"page-{idx}.jpg"
        if ctype not in config.ALLOWED_TYPES and not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported file type for page {idx} ({fname}). Use JPG, PNG or WEBP.",
            )
        raw = await uploaded.read(config.MAX_FILE_BYTES + 1)
        if not raw:
            raise HTTPException(status_code=400, detail=f"Page {idx} ({fname}) is empty.")
        if len(raw) > config.MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail=f"Page {idx} exceeds the 12 MB per-photo limit.")
        total_bytes += len(raw)
        if total_bytes > config.MAX_TOTAL_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Total upload exceeds the configured session limit.")
        prepared.append((fname, ctype or "image/jpeg", raw))

    session_id, was_existing = await run_in_threadpool(
        pipeline.create_session_with_photos,
        files=prepared,
        created_by=user["username"],
        title=title,
        idempotency_key=idempotency_key,
    )
    prepared.clear()
    if auto_process and not was_existing:
        return await run_in_threadpool(pipeline.process_session, session_id)
    return await run_in_threadpool(db.get_session_detail, session_id) or {}


@app.get("/api/sessions")
def list_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    return {"sessions": db.list_sessions(limit=limit)}


@app.get("/api/sessions/{session_id}")
def get_session_route(session_id: str, _user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    detail = db.get_session_detail(session_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Scan session not found.")
    return detail


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, request: Request, _user: dict[str, str] = Depends(require_user)) -> dict[str, str]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        exports = conn.execute("""SELECT file_path FROM generated_exports e JOIN invoice_groups g ON g.id=e.group_id
                                  WHERE g.session_id=?""", (session_id,)).fetchall()
        photos = conn.execute(
            "SELECT original_path, enhanced_path FROM uploaded_photos WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        res = conn.execute("DELETE FROM scan_sessions WHERE id = ?", (session_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Scan session not found.")
    for p in [*photos, *exports]:
        for key in p.keys():
            try:
                Path(p[key]).unlink(missing_ok=True)
            except OSError:
                pass
    return {"status": "deleted"}


@app.post("/api/sessions/{session_id}/classify")
async def classify_session_route(
    session_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return await run_in_threadpool(pipeline.classify_and_group_session, session_id)


@app.post("/api/sessions/{session_id}/extract")
async def extract_session_route(
    session_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return await run_in_threadpool(pipeline.extract_session, session_id)


class ClientOcrLinePayload(BaseModel):
    text: str = Field(max_length=2000)
    confidence: float = Field(ge=0.0, le=1.0)
    poly: list[list[float]] = Field(default_factory=list, max_length=16)
    orig_poly: list[list[float]] = Field(default_factory=list, max_length=16)
    bbox: list[int] = Field(min_length=4, max_length=4)
    orig_bbox: list[int] = Field(min_length=4, max_length=4)


class ClientOcrPagePayload(BaseModel):
    upload_order: int = Field(ge=1, le=200)
    image_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    engine: str = Field(default="paddleocr-js", pattern=r"^paddleocr-js$")
    model_version: str = Field(min_length=1, max_length=128)
    det_model: str = Field(default="PP-OCRv5_mobile_det", max_length=128)
    rec_model: str = Field(default="en_PP-OCRv5_mobile_rec", max_length=128)
    coordinate_system: str = Field(default="xyxy_pixel_top_left", max_length=64)
    width: int = Field(ge=1, le=16000)
    height: int = Field(ge=1, le=16000)
    orig_width: int = Field(ge=1, le=16000)
    orig_height: int = Field(ge=1, le=16000)
    lines: list[ClientOcrLinePayload] = Field(default_factory=list, max_length=5000)
    metrics: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)


class ClientOcrResultsRequest(BaseModel):
    results: list[ClientOcrPagePayload] = Field(min_length=1, max_length=100)


@app.post("/api/sessions/{session_id}/ocr-results")
def save_client_ocr_results(
    session_id: str,
    payload: ClientOcrResultsRequest,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    """
    Persist on-device PaddleOCR results matched strictly by (upload_order, image_sha256).
    Never trusts browser-supplied photo IDs. Idempotent via INSERT OR REPLACE on ocr_cache.
    """
    verify_same_origin(request)
    now = db.utc_now()
    saved_ids: list[str] = []

    with db.get_conn(write=True) as conn:
        srow = conn.execute("SELECT id, created_by FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not srow:
            raise HTTPException(status_code=404, detail="Scan session not found.")
        if srow["created_by"] != user["username"] and user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="You do not own this scan session.")

        photos = conn.execute(
            "SELECT id, upload_order, sha256 FROM uploaded_photos WHERE session_id = ? ORDER BY upload_order",
            (session_id,),
        ).fetchall()
        by_order = {int(r["upload_order"]): r for r in photos}
        if len(payload.results) > len(photos):
            raise HTTPException(status_code=400, detail="OCR results exceed session photo count.")

        for page_res in payload.results:
            photo_row = by_order.get(page_res.upload_order)
            if not photo_row:
                raise HTTPException(status_code=400, detail=f"No photo at upload_order {page_res.upload_order}.")
            if page_res.image_sha256.lower() != str(photo_row["sha256"]).lower():
                raise HTTPException(
                    status_code=409,
                    detail=f"Image SHA-256 mismatch at upload_order {page_res.upload_order}.",
                )
            lines_payload = []
            full_text_lines = []
            for ln in page_res.lines:
                x1, y1, x2, y2 = ln.bbox
                ox1, oy1, ox2, oy2 = ln.orig_bbox
                if not (0 <= x1 <= x2 <= page_res.width and 0 <= y1 <= y2 <= page_res.height):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid bbox coordinates on upload_order {page_res.upload_order}.",
                    )
                if not (0 <= ox1 <= ox2 <= page_res.orig_width and 0 <= oy1 <= oy2 <= page_res.orig_height):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid orig_bbox coordinates on upload_order {page_res.upload_order}.",
                    )
                full_text_lines.append(ln.text)
                lines_payload.append({
                    "text": ln.text,
                    "bbox": ln.bbox,
                    "orig_bbox": ln.orig_bbox,
                    "poly": ln.poly,
                    "orig_poly": ln.orig_poly,
                    "confidence": ln.confidence,
                    "words": [],
                })

            stored = {
                "engine": "paddleocr-js",
                "model_version": page_res.model_version,
                "det_model": page_res.det_model,
                "rec_model": page_res.rec_model,
                "coordinate_system": page_res.coordinate_system,
                "page_number": page_res.upload_order,
                "width": page_res.width,
                "height": page_res.height,
                "orig_width": page_res.orig_width,
                "orig_height": page_res.orig_height,
                "full_text": "\n".join(full_text_lines),
                "words": [],
                "lines": lines_payload,
                "metrics": page_res.metrics,
                "runtime": page_res.runtime,
                "warnings": [],
            }
            photo_id = photo_row["id"]
            conn.execute(
                "INSERT OR REPLACE INTO ocr_cache (photo_id, engine, result_json, created_at) VALUES (?, ?, ?, ?)",
                (photo_id, "paddleocr-js", db.json_dumps(stored), now),
            )
            saved_ids.append(photo_id)

    return {"session_id": session_id, "saved": len(saved_ids), "matched_photo_ids": saved_ids}


@app.get("/api/photos/{photo_id}")
def serve_photo(
    photo_id: str,
    variant: str = Query(default="original", pattern="^(original|enhanced)$"),
    _user: dict[str, str] = Depends(require_user),
) -> FileResponse:
    with db.get_conn() as conn:
        row = conn.execute("SELECT original_path, enhanced_path, content_type FROM uploaded_photos WHERE id = ?", (photo_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Photo not found.")
    path = Path(row["original_path"] if variant == "original" else row["enhanced_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Stored photo file is missing.")
    media = row["content_type"] if variant == "original" else "image/jpeg"
    return FileResponse(path, media_type=media)


# --- Invoice Group Management ---

@app.get("/api/groups/{group_id}")
def get_group_route(group_id: str, _user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    g = db.get_group_detail(group_id)
    if not g:
        raise HTTPException(status_code=404, detail="Invoice group not found.")
    return g


@app.post("/api/sessions/{session_id}/groups")
def create_group_route(
    session_id: str,
    payload: CreateGroupRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    now = db.utc_now()
    gid = db.new_id("grp")
    with db.get_conn(write=True) as conn:
        srow = conn.execute("SELECT id, status FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not srow:
            raise HTTPException(status_code=404, detail="Scan session not found.")
        if srow["status"] == "classifying":
            raise HTTPException(409, "Classification is still running.")
        tpl = pipeline._default_template_id(conn)
        conn.execute(
            """
            INSERT INTO invoice_groups
            (id, session_id, label, status, grouping_confidence, grouping_reason, template_id, is_non_invoice, missing_pages_json, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', 1.0, 'Created manually by operator.', ?, 0, '[]', ?, ?)
            """,
            (gid, session_id, payload.label or "New invoice group", tpl, now, now),
        )
        conn.execute(
            "INSERT INTO invoice_headers (group_id, confidence_json, source_pages_json, updated_at) VALUES (?, '{}', '[]', ?)",
            (gid, now),
        )
        if payload.photo_ids:
            pipeline._move_pages(conn, payload.photo_ids, gid)
    return db.get_group_detail(gid) or {}


@app.post("/api/groups/{group_id}/move-page")
def move_page_route(
    group_id: str,
    payload: MovePageRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    try:
        res = pipeline.move_page_to_group(payload.photo_id, payload.target_group_id, group_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res or {}


@app.post("/api/groups/{group_id}/split")
def split_group_route(
    group_id: str,
    payload: SplitGroupRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    try:
        return pipeline.split_group(group_id, payload.photo_ids, label=payload.label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/groups/merge")
def merge_groups_route(
    payload: MergeGroupsRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    try:
        return pipeline.merge_groups(payload.source_group_id, payload.target_group_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/groups/{group_id}/reorder")
def reorder_pages_route(
    group_id: str,
    payload: ReorderPagesRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return pipeline.reorder_pages(group_id, payload.photo_ids)


@app.patch("/api/groups/{group_id}/pages/{photo_id}")
def set_page_role_route(
    group_id: str,
    photo_id: str,
    payload: SetPageRoleRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        pipeline.require_editable(conn, group_id)
        if payload.role != "invoice_page" and conn.execute(
            "SELECT 1 FROM medicine_items WHERE source_photo_id=? AND group_id=?", (photo_id, group_id)
        ).fetchone():
            raise HTTPException(409, "Page has medicine rows. Review them before excluding it.")
        res = conn.execute(
            "UPDATE invoice_pages SET role = ? WHERE group_id = ? AND photo_id = ?",
            (payload.role, group_id, photo_id),
        )
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Page not found in group.")
        pipeline._reindex_and_rebuild_batches(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.post("/api/groups/{group_id}/extract")
async def extract_group_route(
    group_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return await run_in_threadpool(pipeline.extract_group, group_id)


@app.post("/api/batches/{batch_id}/retry")
def retry_batch_route(
    batch_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    result = pipeline.run_batch_extraction(batch_id)
    with db.get_conn() as conn:
        row = conn.execute("SELECT group_id FROM extraction_batches WHERE id = ?", (batch_id,)).fetchone()
    group = db.get_group_detail(row["group_id"]) if row else None
    return {"result": result, "group": group}


@app.post("/api/groups/{group_id}/cancel")
def cancel_group_route(
    group_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        row = conn.execute("SELECT session_id FROM invoice_groups WHERE id=?", (group_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Invoice group not found.")
        now = db.utc_now()
        res = conn.execute("""UPDATE extraction_batches SET status='cancelled', finished_at=?
                              WHERE group_id=? AND status IN ('pending','running','failed')""", (now, group_id))
        if not res.rowcount:
            raise HTTPException(409, "No active or failed extraction to cancel.")
        conn.execute("UPDATE invoice_groups SET status='cancelled', updated_at=? WHERE id=?", (now, group_id))
        pipeline._refresh_session_status_in_conn(conn, row["session_id"])
    return db.get_group_detail(group_id) or {}


# --- Header, Items, Validation Issues, Approval ---

@app.patch("/api/groups/{group_id}/header")
def update_header_route(
    group_id: str,
    payload: UpdateHeaderRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return get_group_route(group_id, _user)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        pipeline.require_editable(conn, group_id)
        set_clause = ", ".join(f"{k} = ?" for k in data) + ", updated_at = ?"
        conn.execute(f"UPDATE invoice_headers SET {set_clause} WHERE group_id = ?", [*data.values(), now, group_id])
        if "supplier_gstin" in data:
            supplier = pipeline._find_matching_supplier(conn, data["supplier_gstin"])
            conn.execute("UPDATE invoice_groups SET supplier_id=? WHERE id=?", (supplier["id"] if supplier else None, group_id))
        conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL
                        WHERE group_id=? AND item_id IS NULL""", (group_id,))
        # Refresh label if supplier name or invoice number changed.
        if "supplier_name" in data or "invoice_number" in data:
            hrow = conn.execute("SELECT supplier_name, invoice_number FROM invoice_headers WHERE group_id = ?", (group_id,)).fetchone()
            if hrow:
                label = (hrow["supplier_name"] or "Unidentified invoice").strip()
                if hrow["invoice_number"]:
                    label = f"{label} · {hrow['invoice_number'].strip()}"
                conn.execute("UPDATE invoice_groups SET label = ?, updated_at = ? WHERE id = ?", (label, now, group_id))
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.patch("/api/groups/{group_id}/template")
def set_group_template_route(
    group_id: str,
    request: Request,
    template_id: str = Query(...),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        pipeline.require_editable(conn, group_id)
        tpl = conn.execute("SELECT id FROM csv_templates WHERE id = ?", (template_id,)).fetchone()
        if not tpl:
            raise HTTPException(status_code=404, detail="Template not found.")
        conn.execute("UPDATE invoice_groups SET template_id = ?, updated_at = ? WHERE id = ?", (template_id, db.utc_now(), group_id))
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


def _resolve_item_page(conn: sqlite3.Connection, group_id: str, data: dict[str, Any]) -> None:
    if "source_photo_id" not in data and "source_page" not in data:
        return
    pid, number = data.get("source_photo_id"), data.get("source_page")
    if not pid and number is None:
        data.update(source_photo_id=None, source_page=None)
        return
    page = conn.execute("""SELECT photo_id, page_order FROM invoice_pages WHERE group_id=? AND role='invoice_page'
                           AND (? IS NULL OR photo_id=?) AND (? IS NULL OR page_order=?)""",
                        (group_id, pid, pid, number, number)).fetchone()
    if not page:
        raise HTTPException(400, "Source page does not belong to this invoice.")
    data.update(source_photo_id=page["photo_id"], source_page=page["page_order"])


@app.post("/api/groups/{group_id}/items")
def add_item_route(
    group_id: str,
    payload: MedicineItemPayload,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    data = payload.model_dump()
    item_id = db.new_id("itm")
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        pipeline.require_editable(conn, group_id)
        _resolve_item_page(conn, group_id, data)
        max_order = conn.execute(
            "SELECT COALESCE(MAX(item_order), 0) AS m FROM medicine_items WHERE group_id = ?",
            (group_id,),
        ).fetchone()["m"]
        cols = [
            "id", "group_id", "source_page", "source_photo_id", "row_number", "item_order",
            *pipeline.ITEM_FIELDS,
            "confidence_json", "row_warnings_json", "row_status", "is_duplicate_flag", "manually_edited", "updated_at",
        ]
        vals = [
            item_id, group_id, data.get("source_page"), data.get("source_photo_id"),
            data.get("row_number") or (max_order + 1), max_order + 1,
            *(data.get(f) for f in pipeline.ITEM_FIELDS),
            "{}", db.json_dumps(["Manually added row. Verify against the invoice."]), "review", 0, 1, now,
        ]
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO medicine_items ({', '.join(cols)}) VALUES ({placeholders})", vals)
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.patch("/api/items/{item_id}")
def update_item_route(
    item_id: str,
    payload: MedicineItemPayload,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    data = payload.model_dump(exclude_unset=True)
    with db.get_conn(write=True) as conn:
        row = conn.execute("SELECT group_id FROM medicine_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Medicine item not found.")
        group_id = row["group_id"]
        pipeline.require_editable(conn, group_id)
        if not data:
            return db.get_group_detail(group_id) or {}
        _resolve_item_page(conn, group_id, data)
        set_clause = ", ".join(f"{k} = ?" for k in data) + ", manually_edited = 1, updated_at = ?"
        conn.execute(f"UPDATE medicine_items SET {set_clause} WHERE id = ?", [*data.values(), db.utc_now(), item_id])
        conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL
                        WHERE group_id=? AND (item_id=? OR item_id IS NULL)""", (group_id, item_id))
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.delete("/api/items/{item_id}")
def delete_item_route(
    item_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        row = conn.execute("SELECT group_id FROM medicine_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Medicine item not found.")
        group_id = row["group_id"]
        pipeline.require_editable(conn, group_id)
        conn.execute("DELETE FROM medicine_items WHERE id = ?", (item_id,))
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.post("/api/issues/{issue_id}/acknowledge")
def acknowledge_issue_route(
    issue_id: str,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn() as conn:
        row = conn.execute("SELECT group_id, code FROM validation_issues WHERE id = ?", (issue_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Validation issue not found.")
        if row["code"] == "INVALID_NUMBER":
            raise HTTPException(409, "Correct the invalid number or clear the unreadable value before approval.")
        if row["code"] == "EMPTY_EXPORT_QUANTITY":
            raise HTTPException(409, "Check the quantity against the photo or change the export mapping.")
        conn.execute(
            "UPDATE validation_issues SET acknowledged = 1, acknowledged_by = ?, acknowledged_at = ? WHERE id = ?",
            (user["username"], db.utc_now(), issue_id),
        )
        gid = row["group_id"]
    return db.get_group_detail(gid) or {}


@app.post("/api/groups/{group_id}/approve")
def approve_group_route(
    group_id: str,
    payload: ApproveGroupRequest,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    """Recheck the invoice and require all open issues to be resolved before approval.

    Correct invalid numbers and blank mapped quantities. Other issues can be confirmed
    after comparing them with the source photos.
    """
    verify_same_origin(request)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        group = pipeline.require_editable(conn, group_id)
        if group["is_non_invoice"] or conn.execute(
            "SELECT 1 FROM extraction_batches WHERE group_id=? AND status!='succeeded'", (group_id,)
        ).fetchone():
            raise HTTPException(409, "Only invoices with completed extraction can be approved.")
        pipeline._validate_in_conn(conn, group_id)
        has_rows = conn.execute("SELECT 1 FROM medicine_items WHERE group_id=?", (group_id,)).fetchone()
        errors = conn.execute("""SELECT COUNT(*) FROM validation_issues
                                 WHERE group_id=? AND (acknowledged=0 OR code IN ('INVALID_NUMBER','EMPTY_EXPORT_QUANTITY'))""",
                              (group_id,)).fetchone()[0]
        if has_rows and not errors:
            conn.execute(
                "INSERT INTO approval_records (id, group_id, approved_by, status, notes, created_at) VALUES (?, ?, ?, 'approved', ?, ?)",
                (db.new_id("apr"), group_id, user["username"], payload.notes, now),
            )
            conn.execute("UPDATE invoice_groups SET status = 'approved', updated_at = ? WHERE id = ?", (now, group_id))
    # Keep newly discovered issues visible even when approval was declined.
    if not has_rows:
        raise HTTPException(409, "Invoice has no medicine rows.")
    if errors:
        raise HTTPException(409, f"Cannot approve: {errors} issue(s) need correction or confirmation against the photo.")
    return db.get_group_detail(group_id) or {}


# --- CSV / Excel Export & Preview ---

def _resolve_group_export_context(group_id: str, template_id: str | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    group = db.get_group_detail(group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Invoice group not found.")
    tpl_id = template_id or group.get("template_id")
    with db.get_conn() as conn:
        trow = conn.execute("SELECT * FROM csv_templates WHERE id = ?", (tpl_id,)).fetchone() if tpl_id else None
        if template_id and not trow:
            raise HTTPException(404, "Template not found.")
        if not trow:
            trow = conn.execute("SELECT * FROM csv_templates ORDER BY is_default DESC, created_at ASC LIMIT 1").fetchone()
        if not trow:
            raise HTTPException(status_code=400, detail="No CSV template configured.")
        template = db.serialize_template(trow)
        supplier = None
        if group.get("supplier_id"):
            srow = conn.execute("SELECT * FROM suppliers WHERE id = ?", (group["supplier_id"],)).fetchone()
            supplier = db.serialize_supplier(srow) if srow else None
    return group, template, supplier


@app.post("/api/groups/{group_id}/preview-export")
def preview_export_route(
    group_id: str,
    request: Request,
    template_id: str | None = Query(default=None),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    group, template, supplier = _resolve_group_export_context(group_id, template_id)
    headers, rows = csv_engine.build_rows_for_template(
        template=template,
        header=group.get("header") or {},
        items=group["items"][:15],
        supplier=supplier,
    )
    return {
        "template_name": template["name"],
        "headers": headers,
        "rows": rows[:15],
        "total_rows": len(group["items"]),
    }


@app.post("/api/groups/{group_id}/export")
def export_group_route(
    group_id: str,
    request: Request,
    template_id: str | None = Query(default=None),
    format: str = Query(default="csv", pattern="^(csv|xlsx)$"),
    user: dict[str, str] = Depends(require_user),
) -> Response:
    verify_same_origin(request)
    # Serialize approval check and archival with edits so stale snapshots cannot regain approval.
    with db.get_conn(write=True) as conn:
        group, template, supplier = _resolve_group_export_context(group_id, template_id)
        if template_id and template_id != group["template_id"]:
            raise HTTPException(409, "Select this template and approve the invoice before export.")
        if group["is_non_invoice"] or any(b["status"] != "succeeded" for b in group["batches"]):
            raise HTTPException(status_code=409, detail="Export blocked: finish extraction first.")
        if group.get("missing_pages"):
            unack_missing = any(i["code"] == "MISSING_PAGES" and not i["acknowledged"] for i in group["issues"])
            if unack_missing:
                raise HTTPException(status_code=409, detail="Export blocked: missing invoice pages detected. Acknowledge or upload missing pages first.")
        if not group.get("items"):
            raise HTTPException(status_code=400, detail="Export blocked: invoice has no medicine items.")
        if group["status"] not in ("approved", "exported"):
            raise HTTPException(status_code=409, detail="Export blocked: approve the invoice after operator review before exporting.")

        if format == "xlsx":
            import re as _re

            headers, rows = csv_engine.build_rows_for_template(
                template=template,
                header=group.get("header") or {},
                items=group.get("items") or [],
                supplier=supplier,
            )
            xlsx_bytes = csv_engine.render_xlsx_bytes(headers, rows)
            safe_inv = _re.sub(r"[^a-zA-Z0-9_-]", "_", str((group.get("header") or {}).get("invoice_number") or group_id))[:60]
            filename = f"{safe_inv}_MediVision.xlsx"
            return Response(
                content=xlsx_bytes,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        exp = csv_engine.generate_and_store_export(
            group_id=group_id,
            template=template,
            header=group.get("header") or {},
            items=group.get("items") or [],
            supplier=supplier,
            generated_by=user["username"],
            conn=conn,
        )
    return Response(
        content=exp["csv_bytes"],
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{exp["filename"]}"',
            "X-Export-Id": exp["id"],
        },
    )


@app.get("/api/exports/{export_id}/download")
def download_export_route(export_id: str, _user: dict[str, str] = Depends(require_user)) -> FileResponse:
    with db.get_conn() as conn:
        row = conn.execute("SELECT filename, file_path FROM generated_exports WHERE id = ?", (export_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Export record not found.")
    path = Path(row["file_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Export file is missing.")
    return FileResponse(path, media_type="text/csv", filename=row["filename"])


# --- Multi-Template Manager (CSV + Excel .xlsx) ---

@app.get("/api/templates")
def list_templates_route(_user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM csv_templates ORDER BY is_default DESC, updated_at DESC").fetchall()
    return {"templates": [db.serialize_template(r) for r in rows]}


@app.post("/api/templates/upload")
def upload_template_route(
    request: Request,
    file: UploadFile = File(...),
    name: str | None = Form(default=None),
    supplier_id: str | None = Form(default=None),
    is_default: bool = Form(default=False),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    fname = file.filename or "template.csv"
    if not fname.lower().endswith((".csv", ".xlsx")):
        raise HTTPException(status_code=415, detail="Only .csv and .xlsx template files are supported.")
    raw = file.file.read(config.MAX_FILE_BYTES + 1)
    if len(raw) > config.MAX_FILE_BYTES:
        raise HTTPException(413, "Template exceeds the upload limit.")
    if not raw:
        raise HTTPException(status_code=400, detail="Template file is empty.")
    try:
        headers, sample_row = csv_engine.parse_template_file(fname, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    mapping = db.auto_map_headers(headers, sample_row)
    tid = db.new_id("tpl")
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        if supplier_id and not conn.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier_id,)).fetchone():
            raise HTTPException(404, "Supplier not found.")
        if is_default:
            conn.execute("UPDATE csv_templates SET is_default = 0")
        conn.execute(
            """
            INSERT INTO csv_templates
            (id, name, supplier_id, source_filename, headers_json, sample_row_json, mapping_json, encoding, is_default, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'utf-8-sig', ?, ?, ?)
            """,
            (
                tid,
                (name or Path(fname).stem).strip(),
                supplier_id or None,
                fname,
                db.json_dumps(headers),
                db.json_dumps(sample_row),
                db.json_dumps(mapping),
                1 if is_default else 0,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM csv_templates WHERE id = ?", (tid,)).fetchone()
    return db.serialize_template(row)


@app.put("/api/templates/{template_id}")
def update_template_route(
    template_id: str,
    payload: SaveTemplateMappingRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        existing = conn.execute("SELECT * FROM csv_templates WHERE id = ?", (template_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Template not found.")
        if payload.supplier_id and not conn.execute("SELECT 1 FROM suppliers WHERE id=?", (payload.supplier_id,)).fetchone():
            raise HTTPException(404, "Supplier not found.")
        if db.json_loads(existing["mapping_json"]) != payload.mapping or (
            "encoding" in payload.model_fields_set and existing["encoding"] != payload.encoding
        ):
            conn.execute("""UPDATE invoice_groups SET status='review' WHERE template_id=?
                            AND status IN ('approved','exported')""", (template_id,))
        if payload.is_default:
            conn.execute("UPDATE csv_templates SET is_default = 0")
        conn.execute(
            """
            UPDATE csv_templates
            SET name = ?, supplier_id = ?, mapping_json = ?, date_format = ?, encoding = ?, is_default = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                payload.name or existing["name"],
                payload.supplier_id if payload.supplier_id is not None else existing["supplier_id"],
                db.json_dumps(payload.mapping),
                payload.date_format if "date_format" in payload.model_fields_set else existing["date_format"],
                payload.encoding if "encoding" in payload.model_fields_set else existing["encoding"],
                existing["is_default"] if payload.is_default is None else (1 if payload.is_default else 0),
                db.utc_now(),
                template_id,
            ),
        )
        row = conn.execute("SELECT * FROM csv_templates WHERE id = ?", (template_id,)).fetchone()
    return db.serialize_template(row)


@app.delete("/api/templates/{template_id}")
def delete_template_route(
    template_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, str]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM csv_templates").fetchone()["c"]
        if count <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the only remaining template.")
        conn.execute("UPDATE suppliers SET default_template_id=NULL WHERE default_template_id=?", (template_id,))
        conn.execute("UPDATE invoice_groups SET status='review' WHERE template_id=? AND status IN ('approved','exported')",
                     (template_id,))
        res = conn.execute("DELETE FROM csv_templates WHERE id = ?", (template_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Template not found.")
        if not conn.execute("SELECT 1 FROM csv_templates WHERE is_default=1").fetchone():
            conn.execute("UPDATE csv_templates SET is_default=1 WHERE id=?", (pipeline._default_template_id(conn),))
    return {"status": "deleted"}


# --- Supplier Profiles ---

@app.get("/api/suppliers")
def list_suppliers_route(_user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM suppliers ORDER BY name ASC").fetchall()
    return {"suppliers": [db.serialize_supplier(r) for r in rows]}


def _check_supplier(conn: sqlite3.Connection, payload: SupplierProfileRequest, gstin: str | None, sid: str) -> None:
    if not payload.name.strip():
        raise HTTPException(400, "Supplier name is required.")
    if gstin and conn.execute("SELECT 1 FROM suppliers WHERE gstin=? AND id!=?", (gstin, sid)).fetchone():
        raise HTTPException(409, "A supplier with this GSTIN already exists.")
    if payload.default_template_id and not conn.execute(
        "SELECT 1 FROM csv_templates WHERE id=?", (payload.default_template_id,)
    ).fetchone():
        raise HTTPException(404, "Default template not found.")


@app.post("/api/suppliers")
def create_supplier_route(
    payload: SupplierProfileRequest,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    sid = db.new_id("sup")
    now = db.utc_now()
    gstin = norm_gstin(payload.gstin) or None
    with db.get_conn(write=True) as conn:
        _check_supplier(conn, payload, gstin, sid)
        conn.execute(
            """
            INSERT INTO suppliers
            (id, name, gstin, layout_notes, default_date_format, scheme_rules_json, validation_rules_json,
             default_template_id, product_code_map_json, corrections_json, approved_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)
            """,
            (
                sid,
                payload.name.strip(),
                gstin,
                payload.layout_notes,
                payload.default_date_format,
                db.json_dumps(payload.scheme_rules),
                db.json_dumps(payload.validation_rules),
                payload.default_template_id,
                db.json_dumps(payload.product_code_map),
                user["username"],
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (sid,)).fetchone()
    return db.serialize_supplier(row)


@app.put("/api/suppliers/{supplier_id}")
def update_supplier_route(
    supplier_id: str,
    payload: SupplierProfileRequest,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    gstin = norm_gstin(payload.gstin) or None
    with db.get_conn(write=True) as conn:
        _check_supplier(conn, payload, gstin, supplier_id)
        current = conn.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if not current:
            raise HTTPException(404, "Supplier profile not found.")
        if ("product_code_map" in payload.model_fields_set and
                db.json_loads(current["product_code_map_json"], {}) != payload.product_code_map):
            conn.execute("UPDATE invoice_groups SET status='review' WHERE supplier_id=? AND status IN ('approved','exported')",
                         (supplier_id,))
        res = conn.execute(
            """
            UPDATE suppliers
            SET name = ?, gstin = ?, layout_notes = ?, default_date_format = ?,
                scheme_rules_json = ?, validation_rules_json = ?, default_template_id = ?,
                product_code_map_json = ?, approved_by = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                payload.name.strip(),
                gstin,
                payload.layout_notes,
                payload.default_date_format,
                db.json_dumps(payload.scheme_rules) if "scheme_rules" in payload.model_fields_set else current["scheme_rules_json"],
                db.json_dumps(payload.validation_rules) if "validation_rules" in payload.model_fields_set else current["validation_rules_json"],
                payload.default_template_id,
                db.json_dumps(payload.product_code_map) if "product_code_map" in payload.model_fields_set else current["product_code_map_json"],
                user["username"],
                db.utc_now(),
                supplier_id,
            ),
        )
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Supplier profile not found.")
        row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
    return db.serialize_supplier(row)


@app.delete("/api/suppliers/{supplier_id}")
def delete_supplier_route(
    supplier_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, str]:
    verify_same_origin(request)
    with db.get_conn() as conn:
        conn.execute("UPDATE invoice_groups SET status='review' WHERE supplier_id=? AND status IN ('approved','exported')",
                     (supplier_id,))
        res = conn.execute("DELETE FROM suppliers WHERE id = ?", (supplier_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Supplier profile not found.")
    return {"status": "deleted"}


# --- Critical-Field Evidence & High-Res Crop Endpoints (v0.3) ---

class CorrectEvidenceRequest(BaseModel):
    raw_value: str = Field(min_length=1)


def _serialize_evidence(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["source_bbox"] = db.json_loads(d.pop("source_bbox_json", None), None)
    d["confirmed"] = bool(d.get("confirmed"))
    crop_path = d.pop("crop_path", None)
    d["crop_url"] = f"/api/crops/{d['id']}" if crop_path and Path(crop_path).is_file() else None
    return d


@app.get("/api/groups/{group_id}/evidence")
def get_group_evidence_route(group_id: str, _user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM critical_field_evidence WHERE group_id = ? AND item_id IS NULL ORDER BY field_name ASC",
            (group_id,),
        ).fetchall()
    return {"evidence": [_serialize_evidence(r) for r in rows]}


@app.post("/api/groups/{group_id}/evidence/verify")
async def verify_group_evidence_route(
    group_id: str,
    request: Request,
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    from backend import critical_fields, ocr_engine

    group = db.get_group_detail(group_id)
    if not group:
        raise HTTPException(404, "Invoice group not found.")
    pages = group.get("pages") or []
    if not pages:
        raise HTTPException(400, "Invoice group has no pages.")

    def _run_verify() -> list[dict[str, Any]]:
        engine = ocr_engine.get_ocr_engine()
        primary = pages[0]
        photo_path = primary.get("enhanced_path") or primary.get("original_path")
        ocr_result, reconciled = critical_fields.verify_critical_fields_for_photo(
            photo_path=photo_path,
            ocr_engine=engine,
            vision_header=group.get("header") or {},
            photo_id=primary["id"],
            page_number=int(primary.get("page_order") or 1),
        )
        now = db.utc_now()
        with db.get_conn(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ocr_cache (photo_id, engine, result_json, created_at) VALUES (?, ?, ?, ?)",
                (primary["id"], engine.name, db.json_dumps(ocr_result.to_dict()), now),
            )
            for field_name, rec in reconciled.items():
                existing = conn.execute(
                    "SELECT id, corrected_value, corrected_by, corrected_at, confirmed, confirmed_by, confirmed_at FROM critical_field_evidence WHERE group_id = ? AND field_name = ? AND item_id IS NULL",
                    (group_id, field_name),
                ).fetchone()
                ev_id = existing["id"] if existing else db.new_id("cfe")
                crop_path_str: str | None = None
                if rec.get("source_bbox") and photo_path:
                    try:
                        crop_path_str = str(critical_fields.save_field_crop(photo_path, rec["source_bbox"], ev_id))
                    except Exception:
                        crop_path_str = None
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
                        rec["raw_value"], rec["normalized_value"], rec["ocr_value"], rec["vision_value"],
                        existing["corrected_value"] if existing else None,
                        existing["corrected_by"] if existing else None,
                        existing["corrected_at"] if existing else None,
                        rec["confidence"], rec["status"], rec["ambiguity_reason"],
                        rec["source_page"], rec["source_photo_id"],
                        db.json_dumps(rec["source_bbox"]) if rec.get("source_bbox") else None,
                        crop_path_str,
                        existing["confirmed"] if existing else 0,
                        existing["confirmed_by"] if existing else None,
                        existing["confirmed_at"] if existing else None,
                        now,
                    ),
                )
            rows = conn.execute(
                "SELECT * FROM critical_field_evidence WHERE group_id = ? AND item_id IS NULL ORDER BY field_name ASC",
                (group_id,),
            ).fetchall()
        return [_serialize_evidence(r) for r in rows]

    evidence = await run_in_threadpool(_run_verify)
    return {"evidence": evidence}


@app.post("/api/groups/{group_id}/evidence/{field_name}/confirm")
def confirm_evidence_route(
    group_id: str,
    field_name: str,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        res = conn.execute(
            "UPDATE critical_field_evidence SET confirmed = 1, confirmed_by = ?, confirmed_at = ?, status = 'verified', updated_at = ? WHERE group_id = ? AND field_name = ? AND item_id IS NULL",
            (user["username"], now, now, group_id, field_name),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Evidence record not found.")
        row = conn.execute(
            "SELECT * FROM critical_field_evidence WHERE group_id = ? AND field_name = ? AND item_id IS NULL",
            (group_id, field_name),
        ).fetchone()
    return _serialize_evidence(row)


@app.patch("/api/groups/{group_id}/evidence/{field_name}")
def correct_evidence_route(
    group_id: str,
    field_name: str,
    payload: CorrectEvidenceRequest,
    request: Request,
    user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    from backend.critical_fields import normalize_identifier_for_search

    raw_val = payload.raw_value.strip()
    norm_val = normalize_identifier_for_search(raw_val)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        existing = conn.execute(
            "SELECT id FROM critical_field_evidence WHERE group_id = ? AND field_name = ? AND item_id IS NULL",
            (group_id, field_name),
        ).fetchone()
        if not existing:
            raise HTTPException(404, "Evidence record not found.")
        # Preserve original ocr_value & vision_value untouched!
        conn.execute(
            """
            UPDATE critical_field_evidence
            SET raw_value = ?, normalized_value = ?, corrected_value = ?, corrected_by = ?, corrected_at = ?,
                confirmed = 1, confirmed_by = ?, confirmed_at = ?, status = 'verified', ambiguity_reason = NULL, updated_at = ?
            WHERE id = ?
            """,
            (raw_val, norm_val, raw_val, user["username"], now, user["username"], now, now, existing["id"]),
        )
        if field_name == "invoice_number":
            conn.execute(
                "UPDATE invoice_headers SET invoice_number = ?, invoice_number_raw = ?, invoice_number_normalized = ?, updated_at = ? WHERE group_id = ?",
                (raw_val, raw_val, norm_val, now, group_id),
            )
        elif field_name == "supplier_gstin":
            conn.execute(
                "UPDATE invoice_headers SET supplier_gstin = ?, supplier_gstin_raw = ?, updated_at = ? WHERE group_id = ?",
                (raw_val, raw_val, now, group_id),
            )
        elif field_name == "buyer_gstin":
            conn.execute(
                "UPDATE invoice_headers SET buyer_gstin = ?, buyer_gstin_raw = ?, updated_at = ? WHERE group_id = ?",
                (raw_val, raw_val, now, group_id),
            )
        elif field_name in ("invoice_date", "order_number", "irn"):
            conn.execute(
                f"UPDATE invoice_headers SET {field_name} = ?, updated_at = ? WHERE group_id = ?",
                (raw_val, now, group_id),
            )
        pipeline._validate_in_conn(conn, group_id)
        row = conn.execute("SELECT * FROM critical_field_evidence WHERE id = ?", (existing["id"],)).fetchone()
    return _serialize_evidence(row)


@app.get("/api/crops/{crop_id}")
def serve_crop_route(crop_id: str, _user: dict[str, str] = Depends(require_user)) -> FileResponse:
    with db.get_conn() as conn:
        row = conn.execute("SELECT crop_path FROM critical_field_evidence WHERE id = ?", (crop_id,)).fetchone()
    if not row or not row["crop_path"]:
        raise HTTPException(404, "Crop not found.")
    path = Path(row["crop_path"])
    if not path.is_file():
        raise HTTPException(404, "Crop image file is missing.")
    return FileResponse(path, media_type="image/jpeg")


# --- Database Backup ---

@app.get("/api/backup/db")
def backup_database_route(_user: dict[str, str] = Depends(require_user)) -> FileResponse:
    db_path = db.get_db_path()
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Database file not initialized yet.")
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        snapshot = Path(tmp.name)
    try:
        with db.get_conn() as source:
            dest = sqlite3.connect(snapshot)
            try:
                source.backup(dest)
            finally:
                dest.close()
        return FileResponse(snapshot, media_type="application/octet-stream", filename="mediflow_backup.db",
                            background=BackgroundTask(snapshot.unlink, missing_ok=True))
    except Exception:
        snapshot.unlink(missing_ok=True)
        raise


# --- Legacy single-invoice endpoint (kept for backward compatibility with smoke tests) ---

EXTRACTION_INSTRUCTIONS = """
You are an expert document extraction system for Indian pharmaceutical wholesale purchase invoices.
Read every supplied page as one invoice. Extract only information supported by the images.
Return one JSON object with exactly these top-level keys: header, items, warnings.
""".strip()


class LegacyInvoice(BaseModel):
    header: dict[str, Any] = Field(default_factory=dict)
    items: list[dict[str, Any]]
    warnings: list[str] = Field(default_factory=list)


@app.post("/api/extract")
def extract_invoice(
    request: Request,
    files: list[UploadFile] = File(...),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    if not 1 <= len(files) <= MAX_INVOICE_PAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Upload between 1 and {MAX_INVOICE_PAGES} photos for one invoice. The server splits them into batches of up to {IMAGES_PER_REQUEST} pages.",
        )
    total_pages = len(files)
    total_bytes = 0
    for index, uploaded in enumerate(files, 1):
        if uploaded.content_type not in ALLOWED_TYPES:
            raise HTTPException(415, f"Unsupported file type for page {index}. Use JPG, PNG or WEBP.")
        if not uploaded.size:
            raise HTTPException(400, f"Page {index} is empty.")
        if uploaded.size > MAX_FILE_BYTES:
            raise HTTPException(413, f"Page {index} exceeds the upload limit.")
        total_bytes += uploaded.size
    if total_bytes > MAX_TOTAL_UPLOAD_BYTES:
        raise HTTPException(413, "The invoice exceeds the configured upload limit.")

    def extract_chunk(offset: int):
        end = min(offset + IMAGES_PER_REQUEST, total_pages)
        text = (f"These images are original invoice pages {offset+1} through {end} "
                f"of a {total_pages}-page purchase invoice. Images are in page order. "
                "Extract medicine rows visible in these pages only. Include source_page on each row.")
        content = [{"type": "text", "text": text}]
        for upload in files[offset:end]:
            encoded, mime = normalize_image(upload.file.read(MAX_FILE_BYTES + 1))
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
        result, meta = call_json_completion(client, cfg, system_prompt=EXTRACTION_INSTRUCTIONS,
                                            user_content=content, schema_cls=LegacyInvoice,
                                            stage_label=f"pages {offset+1}–{end}")
        return result.model_dump(), {
            "page_start": offset+1, "page_end": end, "pages": end-offset,
            "items_extracted": len(result.items), "prompt_tokens": meta["prompt_tokens"],
            "completion_tokens": meta["completion_tokens"], "finish_reason": meta["finish_reason"],
        }

    with client_scope() as (client, cfg):
        try:
            results = ordered_jobs(extract_chunk, range(0, total_pages, IMAGES_PER_REQUEST))
        except AIExtractionError as exc:
            raise HTTPException(502, str(exc)) from exc

    merged_header: dict[str, Any] = {}
    merged_items: list[dict[str, Any]] = []
    warnings: list[str] = []
    chunk_summaries: list[dict[str, Any]] = []
    for payload, chunk_meta in results:
        chunk_summaries.append(chunk_meta)
        for k, v in payload.get("header", {}).items():
            if v is not None and v != "" and merged_header.get(k) in (None, ""):
                merged_header[k] = v
        for item in payload.get("items", []):
            if isinstance(item, dict):
                merged_items.append(item)
        for w in payload.get("warnings", []):
            if isinstance(w, str) and w.strip():
                warnings.append(w.strip())
    return {
        "header": merged_header,
        "items": merged_items,
        "warnings": list(dict.fromkeys(warnings)),
        "processing": {
            "provider": cfg["provider"],
            "model": cfg["model"],
            "pages_received": total_pages,
            "images_per_request": IMAGES_PER_REQUEST,
            "chunks_total": len(chunk_summaries),
            "chunks": chunk_summaries,
        },
    }
