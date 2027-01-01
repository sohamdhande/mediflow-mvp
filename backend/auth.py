from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import HTTPException, Request, Response

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SESSION_COOKIE_NAME = "mediflow_session"
SESSION_ABSOLUTE_TTL = int(os.getenv("AUTH_SESSION_TTL_SECONDS", str(8 * 3600)))
SESSION_IDLE_TTL = int(os.getenv("AUTH_SESSION_IDLE_SECONDS", str(2 * 3600)))
RATE_LIMIT_WINDOW_SECONDS = 15 * 60
MAX_FAILURES_PER_USER_IP = 5
MAX_FAILURES_PER_IP = 15

# Precomputed dummy hash used when a username does not exist to keep verification timing constant.
_DUMMY_SALT = b"\x00" * 16
_DUMMY_HASH = hashlib.scrypt(
    b"timing-equalizer-placeholder",
    salt=_DUMMY_SALT,
    n=SCRYPT_N,
    r=SCRYPT_R,
    p=SCRYPT_P,
    dklen=SCRYPT_DKLEN,
)

_lock = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}
_failures_user_ip: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_failures_ip: dict[str, deque[float]] = defaultdict(deque)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(derived).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"))
        expected = base64.b64decode(parts[5].encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def load_users() -> dict[str, dict[str, str]]:
    raw = os.getenv("AUTH_USERS_JSON", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    users: dict[str, dict[str, str]] = {}
    for username, info in parsed.items():
        if not isinstance(username, str) or not isinstance(info, dict):
            continue
        pw_hash = info.get("hash")
        if not isinstance(pw_hash, str) or not pw_hash.startswith("scrypt$"):
            continue
        key = username.strip().lower()
        users[key] = {
            "username": username.strip(),
            "hash": pw_hash,
            "name": str(info.get("name") or username.strip()),
            "role": str(info.get("role") or "operator"),
        }
    return users


def _prune_window(bucket: deque[float], now: float) -> None:
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS
    while bucket and bucket[0] < cutoff:
        bucket.popleft()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_rate_limit(request: Request, username: str) -> None:
    now = time.monotonic()
    ip = _client_ip(request)
    user_key = (ip, username.strip().lower())
    with _lock:
        user_bucket = _failures_user_ip[user_key]
        ip_bucket = _failures_ip[ip]
        _prune_window(user_bucket, now)
        _prune_window(ip_bucket, now)
        if len(user_bucket) >= MAX_FAILURES_PER_USER_IP or len(ip_bucket) >= MAX_FAILURES_PER_IP:
            oldest = user_bucket[0] if len(user_bucket) >= MAX_FAILURES_PER_USER_IP else ip_bucket[0]
            retry_after = max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - oldest)))
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts. Please wait before trying again.",
                headers={"Retry-After": str(retry_after)},
            )


def record_login_failure(request: Request, username: str) -> None:
    now = time.monotonic()
    ip = _client_ip(request)
    user_key = (ip, username.strip().lower())
    with _lock:
        _prune_window(_failures_user_ip[user_key], now)
        _prune_window(_failures_ip[ip], now)
        _failures_user_ip[user_key].append(now)
        _failures_ip[ip].append(now)


def clear_login_failures(request: Request, username: str) -> None:
    ip = _client_ip(request)
    user_key = (ip, username.strip().lower())
    with _lock:
        _failures_user_ip.pop(user_key, None)


def authenticate_user(username: str, password: str) -> dict[str, str] | None:
    users = load_users()
    key = username.strip().lower()
    user = users.get(key)
    if user is None:
        # Equalize timing for unknown usernames.
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_DUMMY_SALT,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            dklen=SCRYPT_DKLEN,
        )
        hmac.compare_digest(derived, _DUMMY_HASH)
        return None
    if not verify_password(password, user["hash"]):
        return None
    return {
        "username": user["username"],
        "name": user["name"],
        "role": user["role"],
    }


def _cleanup_expired_sessions(now: float) -> None:
    expired = [
        sid
        for sid, data in _sessions.items()
        if now >= data["expires_at"] or (now - data["last_seen"]) >= SESSION_IDLE_TTL
    ]
    for sid in expired:
        _sessions.pop(sid, None)


def _persist_session(sid: str, data: dict[str, Any]) -> None:
    try:
        from backend import db
        with db.get_conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS auth_sessions (
                    sid TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ? OR (? - last_seen) >= ?", (data["created_at"], data["created_at"], SESSION_IDLE_TTL))
            conn.execute(
                "INSERT OR REPLACE INTO auth_sessions (sid, username, name, role, created_at, last_seen, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, data["username"], data["name"], data["role"], data["created_at"], data["last_seen"], data["expires_at"]),
            )
    except Exception:
        pass


def _load_persisted_session(sid: str) -> dict[str, Any] | None:
    try:
        from backend import db
        with db.get_conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS auth_sessions (
                    sid TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            row = conn.execute("SELECT username, name, role, created_at, last_seen, expires_at FROM auth_sessions WHERE sid = ?", (sid,)).fetchone()
            return dict(row) if row else None
    except Exception:
        return None


def _delete_persisted_session(sid: str) -> None:
    try:
        from backend import db
        with db.get_conn() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE sid = ?", (sid,))
    except Exception:
        pass


def create_session(user: dict[str, str]) -> str:
    now = time.time()
    sid = secrets.token_urlsafe(32)
    data = {
        "username": user["username"],
        "name": user["name"],
        "role": user["role"],
        "created_at": now,
        "last_seen": now,
        "expires_at": now + SESSION_ABSOLUTE_TTL,
    }
    with _lock:
        _cleanup_expired_sessions(now)
        _sessions[sid] = data
    _persist_session(sid, data)
    return sid


def get_session(request: Request) -> dict[str, str] | None:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if not sid:
        return None
    now = time.time()
    with _lock:
        data = _sessions.get(sid)
    if not data:
        data = _load_persisted_session(sid)
        if not data:
            return None
        with _lock:
            _sessions[sid] = data
    if now >= data["expires_at"] or (now - data["last_seen"]) >= SESSION_IDLE_TTL:
        with _lock:
            _sessions.pop(sid, None)
        _delete_persisted_session(sid)
        return None
    with _lock:
        data["last_seen"] = now
    return {
        "username": data["username"],
        "name": data["name"],
        "role": data["role"],
    }


def destroy_session(request: Request) -> None:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if not sid:
        return
    with _lock:
        _sessions.pop(sid, None)
    _delete_persisted_session(sid)


def cookie_is_secure(request: Request) -> bool:
    env_flag = os.getenv("AUTH_COOKIE_SECURE", "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    if env_flag in ("0", "false", "no"):
        return False
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip().lower()
    return proto == "https"


def set_session_cookie(response: Response, request: Request, sid: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=sid,
        max_age=SESSION_ABSOLUTE_TTL,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_is_secure(request),
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_is_secure(request),
    )


def verify_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    host = host.split(",")[0].strip().lower()
    try:
        from urllib.parse import urlparse

        parsed = urlparse(origin)
        origin_host = parsed.netloc.lower()
    except Exception:
        origin_host = ""
    if not origin_host or origin_host != host:
        raise HTTPException(status_code=403, detail="Cross-origin request rejected.")


def require_user(request: Request) -> dict[str, str]:
    user = get_session(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return user


def reset_auth_state_for_tests() -> None:
    with _lock:
        _sessions.clear()
        _failures_user_ip.clear()
        _failures_ip.clear()

