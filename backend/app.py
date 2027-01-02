from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from backend import alerts, config, csv_engine, db, pipeline, sync_vault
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
    require_admin,
    require_user,
    set_session_cookie,
    verify_same_origin,
)
from backend.grouping import norm_gstin
from backend.review_policy import CORRECTION_REQUIRED
from backend.preprocess import normalize_image
from backend.schemas import (
    ApplySupplierRequest,
    ApproveGroupRequest,
    LayoutDecision,
    CreateGroupRequest,
    MedicineItemPayload,
    MergeGroupsRequest,
    MovePageRequest,
    ReorderPagesRequest,
    SavedLayoutUpdate,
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
    with db.get_conn(write=True) as conn:
        conn.execute("""UPDATE scan_jobs SET status='failed', error='Server restarted. Resume this scan.'
                        WHERE status='running'""")
    _run_retention_cleanup()
    alerts.send_telegram_alert("✅ MediFlow server started.", key="startup", cooldown=60)
    yield


def _run_retention_cleanup() -> None:
    try:
        days = int(os.getenv("RETENTION_DAYS", "0") or "0")
    except ValueError:
        days = 0
    if days <= 0:
        return
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")
    removed = []
    with db.get_conn(write=True) as conn:
        sids = [r["id"] for r in conn.execute("SELECT id FROM scan_sessions WHERE updated_at < ?", (cutoff,)).fetchall()]
        for sid in sids:
            for tbl_sql in (
                "SELECT file_path FROM generated_exports e JOIN invoice_groups g ON g.id=e.group_id WHERE g.session_id=?",
                "SELECT crop_path FROM critical_field_evidence e JOIN invoice_groups g ON g.id=e.group_id WHERE g.session_id=? AND e.crop_path IS NOT NULL",
                "SELECT original_path, enhanced_path FROM uploaded_photos WHERE session_id=?",
            ):
                for row in conn.execute(tbl_sql, (sid,)).fetchall():
                    removed.extend(row[k] for k in row.keys() if row[k])
            conn.execute("DELETE FROM scan_sessions WHERE id = ?", (sid,))
    for p in removed:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass


app = FastAPI(title="MediFlow Purchase Scanner", version=config.APP_VERSION, lifespan=lifespan)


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
        path in ("/", "/login", "/static/app.js", "/static/local-vault.js")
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


@app.get("/static/local-vault.js")
def static_local_vault_js(_user: dict[str, str] = Depends(require_user)) -> FileResponse:
    return FileResponse(FRONTEND / "local-vault.js", media_type="application/javascript")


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
    hashed = filepath.startswith(("assets/", "paddle-client-"))
    headers = {"Cache-Control": "private, max-age=604800, immutable" if hashed else "private, no-store"}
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
def logout(request: Request, response: Response) -> dict[str, Any]:
    verify_same_origin(request)
    destroy_session(request)
    clear_session_cookie(response, request)
    return {
        "status": "signed_out",
        "persistent_storage": config.is_storage_confirmed_persistent(),
    }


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
        "version": config.APP_VERSION,
        "ai_provider": provider,
        "ai_configured": configured,
        "model": cfg.get("model"),
        "temporary_storage": os.getenv("MEDIFLOW_TEMPORARY_STORAGE", "").lower() == "true",
        "persistent_storage": config.is_storage_confirmed_persistent(),
        "max_file_bytes": config.MAX_FILE_BYTES,
        "max_total_upload_bytes": config.MAX_TOTAL_UPLOAD_BYTES,
        "max_photos": config.MAX_INVOICE_PAGES,
        "max_invoice_pages": config.MAX_INVOICE_PAGES,
        "max_session_photos": config.MAX_SESSION_PHOTOS,
        "images_per_request": cfg["images_per_request"],
        "ai_max_concurrency": config.AI_MAX_CONCURRENCY,
        "single_pass": cfg["single_pass"],
        "extraction_mode": cfg["extraction_mode"],
        "row_rereads": cfg["row_rereads"],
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

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        prepared: list[tuple[str, str, Path]] = []
        total_bytes = 0
        for idx, uploaded in enumerate(files, start=1):
            ctype = uploaded.content_type or ""
            fname = uploaded.filename or f"page-{idx}.jpg"
            if ctype not in config.ALLOWED_TYPES and not fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                raise HTTPException(
                    status_code=415,
                    detail=f"Unsupported file type for page {idx} ({fname}). Use JPG, PNG or WEBP.",
                )
            tmp_path = tmp_root / f"page-{idx}"
            size = 0
            with tmp_path.open("wb") as out:
                while chunk := await uploaded.read(1024 * 1024):
                    size += len(chunk)
                    if size > config.MAX_FILE_BYTES:
                        raise HTTPException(status_code=413, detail=f"Page {idx} exceeds the 12 MB per-photo limit.")
                    total_bytes += len(chunk)
                    if total_bytes > config.MAX_TOTAL_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="Total upload exceeds the configured session limit.")
                    out.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail=f"Page {idx} ({fname}) is empty.")
            prepared.append((fname, ctype or "image/jpeg", tmp_path))

        session_id, was_existing = await run_in_threadpool(
            pipeline.create_session_with_photos,
            files=prepared,
            created_by=user["username"],
            title=title,
            idempotency_key=idempotency_key,
        )
    if auto_process and not was_existing:
        return await run_in_threadpool(pipeline.process_session, session_id)
    return await run_in_threadpool(db.get_session_detail, session_id) or {}


@app.get("/api/sessions")
def list_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _user: dict[str, str] = Depends(require_user),
) -> dict[str, Any]:
    owner = None if _user["role"] == "admin" else _user["username"]
    rows = db.list_sessions(limit=limit + 1, offset=offset, owner=owner)
    return {"sessions": rows[:limit], "has_more": len(rows) > limit}


# Scan-specific resources follow the same owner/admin rule as OCR ingestion.
# Templates and supplier profiles remain shared across the agency.
_SCAN_RESOURCES = {
    "session_id": "scan_sessions s WHERE s.id=?",
    "photo_id": "uploaded_photos p JOIN scan_sessions s ON s.id=p.session_id WHERE p.id=?",
    "group_id": "invoice_groups g JOIN scan_sessions s ON s.id=g.session_id WHERE g.id=?",
    **{key: f"{table} t JOIN invoice_groups g ON g.id=t.group_id JOIN scan_sessions s ON s.id=g.session_id WHERE t.id=?"
       for key, table in (("batch_id", "extraction_batches"), ("item_id", "medicine_items"),
                          ("issue_id", "validation_issues"), ("export_id", "generated_exports"),
                          ("crop_id", "critical_field_evidence"))},
}


def _check_access(user: dict[str, str], resource: str, key: str) -> None:
    if user.get("role") == "admin":
        return
    with db.get_conn() as conn:
        row = conn.execute("SELECT s.created_by FROM " + _SCAN_RESOURCES[resource], (key,)).fetchone()
    if not row:
        raise HTTPException(404, "Scan resource not found.")
    if row["created_by"] != user["username"]:
        raise HTTPException(403, "You do not own this scan session.")


def scan_user(request: Request, user: dict[str, str] = Depends(require_user)) -> dict[str, str]:
    for resource, key in request.path_params.items():
        if resource in _SCAN_RESOURCES:
            _check_access(user, resource, key)
    return user


@app.get("/api/sessions/{session_id}")
def get_session_route(session_id: str, _user: dict[str, str] = Depends(scan_user)) -> dict[str, Any]:
    detail = db.get_session_detail(session_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Scan session not found.")
    return detail


def _process_saved_scan(sid: str, mode: str) -> None:
    error = None
    try:
        with db.get_conn() as conn:
            has_groups = conn.execute("SELECT 1 FROM invoice_groups WHERE session_id=?", (sid,)).fetchone()
        if mode == "group":
            pipeline.classify_and_group_session(sid)
        elif has_groups:
            pipeline.extract_session(sid)
        elif mode == "grid":
            pipeline.process_session(sid, grid=True)
        else:
            pipeline.process_session(sid)
    except HTTPException as exc:
        error = str(exc.detail)
    except Exception as exc:
        logging.getLogger(__name__).warning("Scan %s interrupted (%s)", sid, type(exc).__name__)
        error = "Processing interrupted. Resume the saved scan."
    finally:
        with db.get_conn(write=True) as conn:
            conn.execute("UPDATE scan_jobs SET status=?, error=?, updated_at=? WHERE session_id=?",
                         ("failed" if error else "done", error, db.utc_now(), sid))


@app.post("/api/sessions/{session_id}/process", status_code=202)
def process_saved_scan(session_id: str, request: Request, tasks: BackgroundTasks,
                       mode: str = Query("scan", pattern="^(group|scan|grid)$"),
                       _user: dict[str, str] = Depends(scan_user)):
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        if not conn.execute("SELECT 1 FROM scan_sessions WHERE id=?", (session_id,)).fetchone():
            raise HTTPException(404, "Scan not found.")
        claimed = conn.execute("""INSERT INTO scan_jobs(session_id,status,updated_at) VALUES (?,'running',?)
            ON CONFLICT(session_id) DO UPDATE SET status='running',error=NULL,updated_at=excluded.updated_at
            WHERE scan_jobs.status!='running'""", (session_id, db.utc_now()))
        if claimed.rowcount:
            tasks.add_task(_process_saved_scan, session_id, mode)
    return {"session_id": session_id, "status": "running"}


@app.get("/api/sessions/{session_id}/progress")
def scan_progress(session_id: str, _user: dict[str, str] = Depends(scan_user)):
    with db.get_conn() as conn:
        row = conn.execute("""SELECT s.status AS stage, COALESCE(j.status,'idle') AS status, j.error
                              FROM scan_sessions s LEFT JOIN scan_jobs j ON j.session_id=s.id
                              WHERE s.id=?""", (session_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Scan not found.")
    return dict(row)


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, request: Request, _user: dict[str, str] = Depends(scan_user)) -> dict[str, str]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        if conn.execute("SELECT 1 FROM scan_jobs WHERE session_id=? AND status='running'", (session_id,)).fetchone():
            raise HTTPException(409, "Wait for the scan to finish before deleting it.")
        exports = conn.execute("""SELECT file_path FROM generated_exports e JOIN invoice_groups g ON g.id=e.group_id
                                  WHERE g.session_id=?""", (session_id,)).fetchall()
        crops = conn.execute("""SELECT crop_path FROM critical_field_evidence e JOIN invoice_groups g ON g.id=e.group_id
                                WHERE g.session_id=? AND e.crop_path IS NOT NULL""", (session_id,)).fetchall()
        photos = conn.execute(
            "SELECT original_path, enhanced_path FROM uploaded_photos WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        res = conn.execute("DELETE FROM scan_sessions WHERE id = ?", (session_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Scan session not found.")
    for p in [*photos, *exports, *crops]:
        for key in p.keys():
            if not p[key]:
                continue
            try:
                Path(p[key]).unlink(missing_ok=True)
            except OSError:
                pass
    return {"status": "deleted"}


@app.post("/api/sessions/{session_id}/classify")
async def classify_session_route(
    session_id: str,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return await run_in_threadpool(pipeline.classify_and_group_session, session_id)


@app.post("/api/sessions/{session_id}/extract")
async def extract_session_route(
    session_id: str,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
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
    variant: Literal["original", "enhanced"] = "original"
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
    user: dict[str, str] = Depends(scan_user),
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
            "SELECT id, upload_order, sha256, width, height, enhanced_path FROM uploaded_photos WHERE session_id = ? ORDER BY upload_order",
            (session_id,),
        ).fetchall()
        by_order = {int(r["upload_order"]): r for r in photos}
        if len(payload.results) > len(photos):
            raise HTTPException(status_code=400, detail="OCR results exceed session photo count.")

        seen = set()
        for page_res in payload.results:
            if page_res.upload_order in seen:
                raise HTTPException(400, "Each OCR page must occur once.")
            seen.add(page_res.upload_order)
            photo_row = by_order.get(page_res.upload_order)
            if not photo_row:
                raise HTTPException(status_code=400, detail=f"No photo at upload_order {page_res.upload_order}.")
            digest = photo_row["sha256"]
            dimensions = photo_row["width"], photo_row["height"]
            if page_res.variant == "enhanced":
                from PIL import Image
                try:
                    path = Path(photo_row["enhanced_path"])
                    digest = pipeline.compute_sha256(path.read_bytes())
                    with Image.open(path) as enhanced:
                        dimensions = enhanced.size
                except (OSError, TypeError):
                    raise HTTPException(409, "Prepared page unavailable. Resume with server OCR.")
            if page_res.image_sha256.lower() != digest.lower():
                raise HTTPException(
                    status_code=409,
                    detail=f"Image SHA-256 mismatch at upload_order {page_res.upload_order}.",
                )
            if (page_res.orig_width, page_res.orig_height) != dimensions:
                raise HTTPException(400, "OCR dimensions differ from the selected image.")
            if page_res.coordinate_system != "xyxy_pixel_top_left":
                raise HTTPException(400, "Unexpected OCR coordinate system.")
            if abs(page_res.width * page_res.orig_height - page_res.height * page_res.orig_width) > max(page_res.orig_width, page_res.orig_height):
                raise HTTPException(400, "Incorrect OCR aspect ratio.")
            lines_payload = []
            full_text_lines = []
            for ln in page_res.lines:
                if not ln.text.strip():
                    continue
                x1, y1, x2, y2 = ln.bbox
                ox1, oy1, ox2, oy2 = ln.orig_bbox
                if not (0 <= x1 < x2 <= page_res.width and 0 <= y1 < y2 <= page_res.height):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid bbox coordinates on upload_order {page_res.upload_order}.",
                    )
                if not (0 <= ox1 < ox2 <= page_res.orig_width and 0 <= oy1 < oy2 <= page_res.orig_height):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid orig_bbox coordinates on upload_order {page_res.upload_order}.",
                    )
                for poly, w, h in ((ln.poly, page_res.width, page_res.height), (ln.orig_poly, page_res.orig_width, page_res.orig_height)):
                    if any(len(pt) != 2 or not (0 <= pt[0] <= w and 0 <= pt[1] <= h) for pt in poly):
                        raise HTTPException(400, "Invalid OCR polygon.")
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

            if not lines_payload:
                continue  # Leave server fallback available for blank pages.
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
            if page_res.variant == "enhanced":
                stored["variant"] = "enhanced"
            photo_id = photo_row["id"]
            if conn.execute("SELECT 1 FROM invoice_pages WHERE photo_id=?", (photo_id,)).fetchone():
                existing = conn.execute("SELECT result_json FROM ocr_cache WHERE photo_id=? AND engine='paddleocr-js'", (photo_id,)).fetchone()
                if existing and db.json_loads(existing[0]) == stored:
                    saved_ids.append(photo_id)
                    continue
                raise HTTPException(409, "OCR submission closed after grouping. Resume the existing scan.")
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
    _user: dict[str, str] = Depends(scan_user),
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
def get_group_route(group_id: str, _user: dict[str, str] = Depends(scan_user)) -> dict[str, Any]:
    g = db.get_group_detail(group_id)
    if not g:
        raise HTTPException(status_code=404, detail="Invoice group not found.")
    return g


@app.post("/api/sessions/{session_id}/groups")
def create_group_route(
    session_id: str,
    payload: CreateGroupRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    now = db.utc_now()
    gid = db.new_id("grp")
    with db.get_conn(write=True) as conn:
        srow = conn.execute("SELECT id, status FROM scan_sessions WHERE id = ?", (session_id,)).fetchone()
        if not srow:
            raise HTTPException(status_code=404, detail="Scan session not found.")
        if srow["status"] in ("uploaded", "failed", "classifying", "processing"):
            raise HTTPException(409, "Finish grouping and wait for processing to stop before creating a group.")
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
            changed = pipeline._move_pages(conn, payload.photo_ids, gid)
    if payload.photo_ids:
        pipeline.refresh_page_evidence(*changed)
    return db.get_group_detail(gid) or {}


@app.post("/api/groups/{group_id}/move-page")
def move_page_route(
    group_id: str,
    payload: MovePageRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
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
    _user: dict[str, str] = Depends(scan_user),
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
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    _check_access(_user, "group_id", payload.source_group_id)
    _check_access(_user, "group_id", payload.target_group_id)
    try:
        return pipeline.merge_groups(payload.source_group_id, payload.target_group_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/groups/{group_id}/reorder")
def reorder_pages_route(
    group_id: str,
    payload: ReorderPagesRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return pipeline.reorder_pages(group_id, payload.photo_ids)


@app.patch("/api/groups/{group_id}/pages/{photo_id}")
def set_page_role_route(
    group_id: str,
    photo_id: str,
    payload: SetPageRoleRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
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
    pipeline.refresh_page_evidence(group_id)
    return db.get_group_detail(group_id) or {}


@app.post("/api/groups/{group_id}/extract")
async def extract_group_route(
    group_id: str,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return await run_in_threadpool(pipeline.extract_group, group_id)


@app.post("/api/batches/{batch_id}/retry")
def retry_batch_route(
    batch_id: str,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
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
    _user: dict[str, str] = Depends(scan_user),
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

def _save_header(conn, gid, values, username, now):
    from backend.critical_fields import normalize_identifier_for_search, parse_date_preserve_raw
    pipeline.require_editable(conn, gid)
    header = conn.execute("SELECT * FROM invoice_headers WHERE group_id=?", (gid,)).fetchone()
    updates = {field: value for field, value in values.items() if field in pipeline.HEADER_FIELDS and header[field] != value}
    if not updates:
        return
    for field, value in list(updates.items()):
        if field in ("invoice_number", "supplier_gstin", "buyer_gstin"):
            updates[field + "_raw"] = value
        normalized = normalize_identifier_for_search(value) or None
        if field == "invoice_number":
            updates["invoice_number_normalized"] = normalized
        if field == "invoice_date":
            normalized = parse_date_preserve_raw(value)["normalized"]
        conn.execute("""UPDATE critical_field_evidence SET raw_value=?, normalized_value=?,
                     corrected_value=?, corrected_by=?, corrected_at=?, confirmed=0, confirmed_by=NULL,
                     confirmed_at=NULL, status='review', ambiguity_reason='Header edited. Check the new value against the photo.',
                     updated_at=? WHERE group_id=? AND field_name=? AND item_id IS NULL""",
                     (value, normalized, value, username, now, now, gid, field))
    assignments = ", ".join(f"{name}=?" for name in updates)
    conn.execute(f"UPDATE invoice_headers SET {assignments}, updated_at=? WHERE group_id=?", (*updates.values(), now, gid))
    if "supplier_gstin" in updates:
        supplier = pipeline._find_matching_supplier(conn, updates["supplier_gstin"]) or {}
        cur_tpl = conn.execute("SELECT template_id FROM invoice_groups WHERE id=?", (gid,)).fetchone()[0]
        next_tpl = supplier.get("default_template_id") or cur_tpl or pipeline._default_template_id(conn)
        conn.execute("UPDATE invoice_groups SET supplier_id=?,template_id=? WHERE id=?",
                     (supplier.get("id"), next_tpl, gid))
    if "supplier_name" in updates or "invoice_number" in updates:
        name = updates.get("supplier_name", header["supplier_name"]) or "Unidentified invoice"
        number = updates.get("invoice_number", header["invoice_number"])
        conn.execute("UPDATE invoice_groups SET label=? WHERE id=?", (name + (" · " + number if number else ""), gid))
    conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL
                    WHERE group_id=? AND item_id IS NULL AND code NOT LIKE 'OCR_%'""", (gid,))
    for field in values:
        if field in updates:
            conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL,
                         message=? WHERE group_id=? AND code='OCR_AI_CONFLICT' AND field=?""",
                         (f"Check the edited {field} against the photo.", gid, field))
    pipeline._validate_in_conn(conn, gid)


@app.patch("/api/groups/{group_id}/header")
def update_header_route(
    group_id: str,
    payload: UpdateHeaderRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return get_group_route(group_id, _user)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        _save_header(conn, group_id, data, _user["username"], now)
    return db.get_group_detail(group_id) or {}


@app.patch("/api/groups/{group_id}/template")
def set_group_template_route(
    group_id: str,
    request: Request,
    template_id: str = Query(...),
    _user: dict[str, str] = Depends(scan_user),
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
    _user: dict[str, str] = Depends(scan_user),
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
    _user: dict[str, str] = Depends(scan_user),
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
        # A manual edit should resolve a matching observation immediately. A
        # different correction still needs review against the current photo.
        run = conn.execute("SELECT summary_json FROM ocr_runs WHERE group_id=?", (group_id,)).fetchone()
        if run:
            evidence = db.json_loads(run[0], {}).get("row_evidence", {}).get(item_id, {})
            current = conn.execute("SELECT * FROM medicine_items WHERE id=?", (item_id,)).fetchone()
            for field, observed in evidence.get("disputes", {}).items():
                if field not in data or not observed or not current[field]:
                    continue
                if evidence.get("photo") != current["source_photo_id"]:
                    continue
                if pipeline._ocr_equal(field, observed, current[field]):
                    conn.execute("DELETE FROM validation_issues WHERE item_id=? AND field=? AND code='OCR_ROW_CONFLICT'",
                                 (item_id, field))
                else:
                    conn.execute("""UPDATE validation_issues SET message=? WHERE item_id=? AND field=?
                                    AND code='OCR_ROW_CONFLICT'""",
                                 (f"{current['item_name']} · {field.replace('_', ' ')} · OCR read '{observed}'. "
                                  f"The current value is '{current[field]}'.", item_id, field))
        conn.execute("""UPDATE validation_issues SET acknowledged=0, acknowledged_by=NULL, acknowledged_at=NULL
                        WHERE group_id=? AND (item_id=? OR item_id IS NULL)""", (group_id, item_id))
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


@app.delete("/api/items/{item_id}")
def delete_item_route(
    item_id: str,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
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
    user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        row = conn.execute("SELECT group_id, code FROM validation_issues WHERE id = ?", (issue_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Validation issue not found.")
        pipeline.require_editable(conn, row["group_id"])
        if row["code"] == "OCR_AI_CONFLICT":
            raise HTTPException(409, "Choose the printed value or keep the invoice header in OCR evidence.")
        if row["code"] in CORRECTION_REQUIRED:
            raise HTTPException(409, "Correct the extracted values before approval.")
        conn.execute(
            "UPDATE validation_issues SET acknowledged = 1, acknowledged_by = ?, acknowledged_at = ? WHERE id = ?",
            (user["username"], db.utc_now(), issue_id),
        )
        gid = row["group_id"]
        conn.execute("""UPDATE invoice_groups SET status=?,updated_at=?
                        WHERE id=? AND status IN ('error','review','verified')""",
                     (pipeline.open_issue_status(conn, gid), db.utc_now(), gid))
    return db.get_group_detail(gid) or {}


@app.get("/api/items/{item_id}/source")
def item_source(item_id: str, _user: dict[str, str] = Depends(scan_user)):
    from backend.row_reread import crop_bytes
    with db.get_conn() as conn:
        row = conn.execute("""SELECT r.summary_json, p.* FROM medicine_items m
            JOIN ocr_runs r ON r.group_id=m.group_id JOIN uploaded_photos p ON p.id=m.source_photo_id
            WHERE m.id=?""", (item_id,)).fetchone()
    source = db.json_loads(row["summary_json"], {}).get("row_evidence", {}).get(item_id) if row else None
    raw = crop_bytes(row, source) if source and source["photo"] == row["id"] else None
    if not raw:
        raise HTTPException(404, "Source row unavailable.")
    return Response(raw, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@app.put("/api/groups/{group_id}/layouts/{photo_id}")
def map_invoice_columns(group_id: str, photo_id: str, payload: LayoutDecision, request: Request,
                        user: dict[str, str] = Depends(scan_user)):
    verify_same_origin(request)
    return pipeline.apply_layout(group_id, photo_id, payload, user["username"], user_role=user.get("role", "operator"))


@app.post("/api/groups/{group_id}/approve")
def approve_group_route(
    group_id: str,
    payload: ApproveGroupRequest,
    request: Request,
    user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    """Recheck the invoice and require all open issues to be resolved before approval.

    Correct invalid numbers and blank mapped quantities. Other issues can be confirmed
    after comparing them with the source photos.
    """
    verify_same_origin(request)
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        group = pipeline.require_editable(conn, group_id)
        if conn.execute("SELECT 1 FROM scan_jobs WHERE session_id=? AND status='running'", (group["session_id"],)).fetchone():
            raise HTTPException(409, "Wait for verification to finish before approval.")
        if group["is_non_invoice"] or conn.execute(
            "SELECT 1 FROM extraction_batches WHERE group_id=? AND status!='succeeded'", (group_id,)
        ).fetchone():
            raise HTTPException(409, "Only invoices with completed extraction can be approved.")
        pipeline._validate_in_conn(conn, group_id)
        has_rows = conn.execute("SELECT 1 FROM medicine_items WHERE group_id=?", (group_id,)).fetchone()
        errors = conn.execute("SELECT COUNT(*) FROM validation_issues WHERE group_id=? AND acknowledged=0",
                              (group_id,)).fetchone()[0]
        learned = None
        if has_rows and not errors:
            conn.execute(
                "INSERT INTO approval_records (id, group_id, approved_by, status, notes, created_at) VALUES (?, ?, ?, 'approved', ?, ?)",
                (db.new_id("apr"), group_id, user["username"], payload.notes, now),
            )
            conn.execute("UPDATE invoice_groups SET status = 'approved', updated_at = ? WHERE id = ?", (now, group_id))
            if user.get("role") == "admin":
                from backend.supplier_memory import learn_from_approval, save_approved_layouts
                if payload.remember_supplier:
                    learned = learn_from_approval(conn, group_id, user["username"])
                else:
                    saved_n = save_approved_layouts(conn, group_id, user["username"])
                    learned = {"learned": saved_n > 0, "layouts_saved": saved_n}
            elif payload.remember_supplier:
                learned = {"learned": False, "reason": "Only admins can update shared supplier memory."}
    # Keep newly discovered issues visible even when approval was declined.
    if not has_rows:
        raise HTTPException(409, "Invoice has no medicine rows.")
    if errors:
        raise HTTPException(409, f"Cannot approve: {errors} issue(s) need correction or confirmation against the photo.")
    detail = db.get_group_detail(group_id) or {}
    if learned is not None:
        detail["learned"] = learned
    return detail


@app.post("/api/groups/{group_id}/apply-supplier")
def apply_supplier_route(
    group_id: str,
    payload: ApplySupplierRequest,
    request: Request,
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    from backend.supplier_memory import apply_remembered_item_codes

    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        group = pipeline.require_editable(conn, group_id)
        if group["status"] in ("approved", "exported"):
            raise HTTPException(409, "Invoice is already approved.")
        srow = conn.execute("SELECT * FROM suppliers WHERE id = ?", (payload.supplier_id,)).fetchone()
        if not srow:
            raise HTTPException(404, "Supplier profile not found.")
        supplier = db.serialize_supplier(srow)
        conn.execute(
            "UPDATE invoice_groups SET supplier_id = ?, template_id = COALESCE(?, template_id), updated_at = ? WHERE id = ?",
            (supplier["id"], supplier.get("default_template_id"), db.utc_now(), group_id),
        )
        apply_remembered_item_codes(conn, supplier, group_id)
        pipeline._validate_in_conn(conn, group_id)
    return db.get_group_detail(group_id) or {}


# --- CSV / Excel Export & Preview ---

def _resolve_group_export_context(
    group_id: str,
    template_id: str | None,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    def _load(c: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        grow = c.execute("SELECT * FROM invoice_groups WHERE id = ?", (group_id,)).fetchone()
        if not grow:
            raise HTTPException(status_code=404, detail="Invoice group not found.")
        group = db._load_group_detail(c, grow)
        tpl_id = template_id or group.get("template_id")
        trow = c.execute("SELECT * FROM csv_templates WHERE id = ?", (tpl_id,)).fetchone() if tpl_id else None
        if template_id and not trow:
            raise HTTPException(404, "Template not found.")
        if not trow:
            trow = c.execute("SELECT * FROM csv_templates ORDER BY is_default DESC, created_at ASC LIMIT 1").fetchone()
        if not trow:
            raise HTTPException(status_code=400, detail="No CSV template configured.")
        template = db.serialize_template(trow)
        supplier = None
        if group.get("supplier_id"):
            srow = c.execute("SELECT * FROM suppliers WHERE id = ?", (group["supplier_id"],)).fetchone()
            supplier = db.serialize_supplier(srow) if srow else None
        return group, template, supplier

    if conn is not None:
        return _load(conn)
    with db.get_conn() as read_conn:
        read_conn.execute("BEGIN")
        return _load(read_conn)


@app.post("/api/groups/{group_id}/preview-export")
def preview_export_route(
    group_id: str,
    request: Request,
    template_id: str | None = Query(default=None),
    format: str = Query(default="import", pattern="^(csv|xlsx|import)$"),
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    group, template, supplier = _resolve_group_export_context(group_id, template_id)
    headers, rows = csv_engine.build_rows_for_template(
        template=template,
        header=group.get("header") or {},
        items=group["items"],
        supplier=supplier,
    )
    return {
        "template_name": template["name"],
        "headers": [csv_engine.spreadsheet_cell(v) for v in headers] if format == "csv" else headers,
        "rows": [[csv_engine.spreadsheet_cell(v) for v in row] for row in rows] if format == "csv" else rows,
        "formula_like": any(csv_engine.spreadsheet_cell(v) != v for row in [headers, *rows] for v in row),
        "total_rows": len(group["items"]),
    }


@app.post("/api/groups/{group_id}/export")
def export_group_route(
    group_id: str,
    request: Request,
    template_id: str | None = Query(default=None),
    format: str = Query(default="csv", pattern="^(csv|xlsx|import)$"),
    user: dict[str, str] = Depends(scan_user),
) -> Response:
    verify_same_origin(request)
    # Revalidate, check approval, and archive atomically on one write connection.
    # Commit newly discovered issues even when export is refused so operators see them.
    refusal: HTTPException | None = None
    exp: dict[str, Any] | None = None
    with db.get_conn(write=True) as conn:
        previous = conn.execute("SELECT status FROM invoice_groups WHERE id=?", (group_id,)).fetchone()
        if previous and previous["status"] in ("approved", "exported"):
            pipeline._validate_in_conn(conn, group_id)
            conn.execute("UPDATE invoice_groups SET status=? WHERE id=? AND status='verified'",
                         (previous["status"], group_id))
        group, template, supplier = _resolve_group_export_context(group_id, template_id, conn=conn)
        if template_id and template_id != group["template_id"]:
            refusal = HTTPException(409, "Select this template and approve the invoice before export.")
        elif group["is_non_invoice"] or any(b["status"] != "succeeded" for b in group["batches"]):
            refusal = HTTPException(status_code=409, detail="Export blocked: finish extraction first.")
        elif not group.get("items"):
            refusal = HTTPException(status_code=400, detail="Export blocked: invoice has no medicine items.")
        elif any(not issue["acknowledged"] for issue in group["issues"]):
            refusal = HTTPException(409, "Export blocked: resolve all outstanding review issues.")
        elif group["status"] not in ("approved", "exported"):
            refusal = HTTPException(status_code=409, detail="Export blocked: approve the invoice after operator review before exporting.")
        else:
            exp = csv_engine.generate_and_store_export(
                group_id=group_id,
                template=template,
                header=group.get("header") or {},
                items=group.get("items") or [],
                supplier=supplier,
                generated_by=user["username"],
                file_format=format,
                partial=bool(group.get("missing_pages")),
                conn=conn,
            )
    if refusal is not None:
        raise refusal
    assert exp is not None
    return Response(
        content=exp["content"],
        media_type=exp["media_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{exp["filename"]}"',
            "X-Export-Id": exp["id"],
        },
    )


@app.get("/api/exports/{export_id}/download")
def download_export_route(export_id: str, _user: dict[str, str] = Depends(scan_user)) -> FileResponse:
    with db.get_conn() as conn:
        row = conn.execute("SELECT filename, file_path FROM generated_exports WHERE id = ?", (export_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Export record not found.")
    path = Path(row["file_path"])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Export file is missing.")
    return FileResponse(path, media_type=csv_engine.XLSX_TYPE if path.suffix == ".xlsx" else "text/csv", filename=row["filename"])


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
    _user: dict[str, str] = Depends(require_admin),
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


def _clean_format_options(raw: dict[str, Any] | None, current_json: str | None) -> dict[str, Any]:
    existing = db.json_loads(current_json, {})
    merged = {**db.DEFAULT_FORMAT_OPTIONS, **(existing if isinstance(existing, dict) else {})}
    if raw is None:
        return merged
    if "derive_line_taxes" in raw:
        if not isinstance(raw["derive_line_taxes"], bool):
            raise HTTPException(422, "derive_line_taxes must be true or false.")
        merged["derive_line_taxes"] = raw["derive_line_taxes"]
    if "decimal_mode" in raw:
        if raw["decimal_mode"] not in ("preserve", "fixed_2", "strip_zeros"):
            raise HTTPException(422, "Invalid decimal_mode.")
        merged["decimal_mode"] = raw["decimal_mode"]
    if "disc_percent_mode" in raw:
        if raw["disc_percent_mode"] not in ("preserve", "integer", "fixed_2"):
            raise HTTPException(422, "Invalid disc_percent_mode.")
        merged["disc_percent_mode"] = raw["disc_percent_mode"]
    return merged


@app.put("/api/templates/{template_id}")
def update_template_route(
    template_id: str,
    payload: SaveTemplateMappingRequest,
    request: Request,
    _user: dict[str, str] = Depends(require_admin),
) -> dict[str, Any]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
        existing = conn.execute("SELECT * FROM csv_templates WHERE id = ?", (template_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Template not found.")
        if payload.supplier_id and not conn.execute("SELECT 1 FROM suppliers WHERE id=?", (payload.supplier_id,)).fetchone():
            raise HTTPException(404, "Supplier not found.")
        new_opts = _clean_format_options(payload.format_options, existing["format_options_json"])
        old_opts = {**db.DEFAULT_FORMAT_OPTIONS, **(db.json_loads(existing["format_options_json"], {}) or {})}
        if db.json_loads(existing["mapping_json"]) != payload.mapping or (
            "date_format" in payload.model_fields_set and existing["date_format"] != payload.date_format
        ) or (
            "encoding" in payload.model_fields_set and existing["encoding"] != payload.encoding
        ) or old_opts != new_opts:
            conn.execute("""UPDATE invoice_groups SET status='review' WHERE template_id=?
                            AND status IN ('approved','exported')""", (template_id,))
        if payload.is_default:
            conn.execute("UPDATE csv_templates SET is_default = 0")
        conn.execute(
            """
            UPDATE csv_templates
            SET name = ?, supplier_id = ?, mapping_json = ?, date_format = ?, encoding = ?, format_options_json = ?, is_default = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                payload.name or existing["name"],
                payload.supplier_id if payload.supplier_id is not None else existing["supplier_id"],
                db.json_dumps(payload.mapping),
                payload.date_format if "date_format" in payload.model_fields_set else existing["date_format"],
                payload.encoding if "encoding" in payload.model_fields_set else existing["encoding"],
                db.json_dumps(new_opts),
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
    _user: dict[str, str] = Depends(require_admin),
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


@app.get("/api/layouts")
def list_saved_layouts_route(_user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    from backend import column_mapper

    with db.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT l.gstin, l.fingerprint, l.titles, l.mapping, l.confirmed_by, l.updated_at,
                   s.name AS supplier_name
            FROM invoice_layouts l
            LEFT JOIN suppliers s ON s.gstin = l.gstin
            ORDER BY COALESCE(s.name, l.gstin) ASC, l.updated_at DESC
            """
        ).fetchall()
    return {
        "layouts": [
            {
                "gstin": r["gstin"],
                "supplier_name": r["supplier_name"],
                "fingerprint": r["fingerprint"],
                "titles": db.json_loads(r["titles"], []),
                "keys": db.json_loads(r["mapping"], []),
                "confirmed_by": r["confirmed_by"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ],
        "choices": list(column_mapper.CHOICES),
    }


@app.put("/api/layouts/{gstin}/{layout_fingerprint}")
def update_saved_layout_route(
    gstin: str,
    layout_fingerprint: str,
    payload: SavedLayoutUpdate,
    request: Request,
    user: dict[str, str] = Depends(require_admin),
) -> dict[str, Any]:
    from backend import column_mapper

    verify_same_origin(request)
    clean_gstin = gstin.strip().upper()
    if not re.fullmatch(r"[a-f0-9]{64}", layout_fingerprint):
        raise HTTPException(400, "Invalid layout fingerprint.")
    keys = payload.keys
    if column_mapper.ambiguous(keys) or any(k not in column_mapper.CHOICES for k in keys) or "item_name" not in keys:
        raise HTTPException(422, "Map one product description and use each field only once.")
    with db.get_conn(write=True) as conn:
        existing = conn.execute(
            "SELECT titles FROM invoice_layouts WHERE gstin = ? AND fingerprint = ?",
            (clean_gstin, layout_fingerprint),
        ).fetchone()
        if not existing:
            raise HTTPException(404, "Saved layout not found.")
        titles = db.json_loads(existing["titles"], [])
        if len(titles) != len(keys):
            raise HTTPException(422, "Select a field for every saved column.")
        now = db.utc_now()
        conn.execute(
            "UPDATE invoice_layouts SET mapping = ?, confirmed_by = ?, updated_at = ? WHERE gstin = ? AND fingerprint = ?",
            (db.json_dumps(keys), user["username"], now, clean_gstin, layout_fingerprint),
        )
    return {"gstin": clean_gstin, "fingerprint": layout_fingerprint, "titles": titles, "keys": keys, "updated_at": now}


@app.delete("/api/layouts/{gstin}/{layout_fingerprint}")
def delete_saved_layout_route(
    gstin: str,
    layout_fingerprint: str,
    request: Request,
    _user: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    verify_same_origin(request)
    clean_gstin = gstin.strip().upper()
    if not re.fullmatch(r"[a-f0-9]{64}", layout_fingerprint):
        raise HTTPException(400, "Invalid layout fingerprint.")
    with db.get_conn(write=True) as conn:
        res = conn.execute(
            "DELETE FROM invoice_layouts WHERE gstin = ? AND fingerprint = ?",
            (clean_gstin, layout_fingerprint),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Saved layout not found.")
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
    user: dict[str, str] = Depends(require_admin),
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
    user: dict[str, str] = Depends(require_admin),
) -> dict[str, Any]:
    verify_same_origin(request)
    gstin = norm_gstin(payload.gstin) or None
    with db.get_conn(write=True) as conn:
        _check_supplier(conn, payload, gstin, supplier_id)
        current = conn.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if not current:
            raise HTTPException(404, "Supplier profile not found.")
        new_date_fmt = payload.default_date_format if "default_date_format" in payload.model_fields_set else current["default_date_format"]
        new_layout_notes = payload.layout_notes if "layout_notes" in payload.model_fields_set else current["layout_notes"]
        new_default_tpl = payload.default_template_id if "default_template_id" in payload.model_fields_set else current["default_template_id"]
        if (
            current["default_date_format"] != new_date_fmt
            or current["default_template_id"] != new_default_tpl
            or ("product_code_map" in payload.model_fields_set and db.json_loads(current["product_code_map_json"], {}) != payload.product_code_map)
        ):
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
                gstin if "gstin" in payload.model_fields_set else current["gstin"],
                new_layout_notes,
                new_date_fmt,
                db.json_dumps(payload.scheme_rules) if "scheme_rules" in payload.model_fields_set else current["scheme_rules_json"],
                db.json_dumps(payload.validation_rules) if "validation_rules" in payload.model_fields_set else current["validation_rules_json"],
                new_default_tpl,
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
    _user: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    verify_same_origin(request)
    with db.get_conn(write=True) as conn:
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
def get_group_evidence_route(group_id: str, _user: dict[str, str] = Depends(scan_user)) -> dict[str, Any]:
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
    _user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    group = db.get_group_detail(group_id)
    if not group:
        raise HTTPException(404, "Invoice group not found.")
    if not (group.get("pages") or []):
        raise HTTPException(400, "Invoice group has no pages.")

    def _run_verify() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        summary = pipeline.run_ocr_stage_for_group(group_id)
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM critical_field_evidence WHERE group_id = ? AND item_id IS NULL ORDER BY field_name ASC",
                (group_id,),
            ).fetchall()
        return summary, [_serialize_evidence(r) for r in rows]

    summary, evidence = await run_in_threadpool(_run_verify)
    return {"evidence": evidence, "ocr_summary": summary}


@app.post("/api/groups/{group_id}/evidence/{field_name}/confirm")
def confirm_evidence_route(
    group_id: str,
    field_name: str,
    request: Request,
    user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return _resolve_evidence(group_id, field_name, None, request, user)


@app.patch("/api/groups/{group_id}/evidence/{field_name}")
def correct_evidence_route(
    group_id: str,
    field_name: str,
    payload: CorrectEvidenceRequest,
    request: Request,
    user: dict[str, str] = Depends(scan_user),
) -> dict[str, Any]:
    verify_same_origin(request)
    return _resolve_evidence(group_id, field_name, payload.raw_value, request, user)


def _resolve_evidence(group_id, field_name, correction, request, user):
    from backend.critical_fields import normalize_identifier_for_search, parse_date_preserve_raw, validate_gstin_checksum
    if field_name not in ("invoice_number", "supplier_gstin", "buyer_gstin", "invoice_date", "order_number", "irn"):
        raise HTTPException(400, "Unsupported evidence field.")
    now = db.utc_now()
    with db.get_conn(write=True) as conn:
        pipeline.require_editable(conn, group_id)
        row = conn.execute("""SELECT * FROM critical_field_evidence WHERE group_id=? AND field_name=?
                              AND item_id IS NULL""", (group_id, field_name)).fetchone()
        if not row:
            raise HTTPException(404, "Evidence record not found.")
        revision = request.headers.get("if-match")
        if revision and revision != f'"{row["id"]}:{row["updated_at"]}"':
            raise HTTPException(409, "Evidence changed. Refresh and check the photo again.")
        value = (correction if correction is not None else row["raw_value"] or "").strip()
        if not value:
            raise HTTPException(400, "Enter the exact printed value before confirming.")
        if field_name in ("supplier_gstin", "buyer_gstin"):
            ok, err_msg = validate_gstin_checksum(value)
            if not ok:
                raise HTTPException(422, f"Cannot verify invalid {field_name.replace('_', ' ')}: {err_msg}")
        normalized = normalize_identifier_for_search(value)
        if field_name == "invoice_date":
            normalized = parse_date_preserve_raw(value)["normalized"]
        _save_header(conn, group_id, {field_name: value}, user["username"], now)
        conn.execute("""UPDATE critical_field_evidence SET raw_value=?, normalized_value=?, corrected_value=?,
                     corrected_by=?, corrected_at=?, confirmed=1, confirmed_by=?, confirmed_at=?, status='verified',
                     ambiguity_reason=NULL, updated_at=? WHERE id=?""",
                     (value, normalized, value, user["username"], now, user["username"], now, now, row["id"]))
        conn.execute("""DELETE FROM validation_issues WHERE group_id=? AND field=?
                        AND code IN ('OCR_AI_CONFLICT','OCR_HEADER_REVIEW')""", (group_id, field_name))
        conn.execute("""UPDATE invoice_groups SET updated_at=?, status=CASE WHEN status IN ('review','error','verified')
                        THEN ? ELSE status END WHERE id=?""", (now, pipeline.open_issue_status(conn, group_id), group_id))
        return _serialize_evidence(conn.execute("SELECT * FROM critical_field_evidence WHERE id=?", (row["id"],)).fetchone())


@app.get("/api/crops/{crop_id}")
def serve_crop_route(crop_id: str, _user: dict[str, str] = Depends(scan_user)) -> FileResponse:
    with db.get_conn() as conn:
        row = conn.execute("SELECT crop_path FROM critical_field_evidence WHERE id = ?", (crop_id,)).fetchone()
    if not row or not row["crop_path"]:
        raise HTTPException(404, "Crop not found.")
    path = Path(row["crop_path"])
    if not path.is_file():
        raise HTTPException(404, "Crop image file is missing.")
    return FileResponse(path, media_type="image/jpeg")


# --- Database Backup ---

@app.get("/api/sync/status")
def sync_status_route(user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    return sync_vault.get_status(user)


@app.get("/api/sync/export")
def sync_export_route(user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    return sync_vault.export_snapshot(user)


@app.post("/api/sync/restore")
async def sync_restore_route(request: Request, user: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
    verify_same_origin(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > sync_vault.MAX_SYNC_BYTES:
            raise HTTPException(status_code=413, detail="Backup payload exceeds 16 MB limit.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON backup file.") from exc
    try:
        return sync_vault.restore_snapshot(payload, user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/backup/db")
def backup_database_route(_user: dict[str, str] = Depends(require_admin)) -> FileResponse:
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
                # Never include active session tokens in downloaded backups.
                if dest.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_sessions'").fetchone():
                    dest.execute("DELETE FROM auth_sessions")
                    dest.commit()
                    dest.execute("VACUUM")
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
    raw_pages: list[bytes] = []
    for index, uploaded in enumerate(files, 1):
        if uploaded.content_type not in ALLOWED_TYPES:
            raise HTTPException(415, f"Unsupported file type for page {index}. Use JPG, PNG or WEBP.")
        raw = uploaded.file.read(MAX_FILE_BYTES + 1)
        if not raw:
            raise HTTPException(400, f"Page {index} is empty.")
        if len(raw) > MAX_FILE_BYTES:
            raise HTTPException(413, f"Page {index} exceeds the upload limit.")
        total_bytes += len(raw)
        if total_bytes > MAX_TOTAL_UPLOAD_BYTES:
            raise HTTPException(413, "The invoice exceeds the configured upload limit.")
        raw_pages.append(raw)

    def extract_chunk(offset: int):
        end = min(offset + IMAGES_PER_REQUEST, total_pages)
        text = (f"These images are original invoice pages {offset+1} through {end} "
                f"of a {total_pages}-page purchase invoice. Images are in page order. "
                "Extract medicine rows visible in these pages only. Include source_page on each row.")
        content = [{"type": "text", "text": text}]
        for raw in raw_pages[offset:end]:
            encoded, mime = normalize_image(raw)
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
