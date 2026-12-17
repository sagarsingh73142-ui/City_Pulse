"""CityPulse Flask application.

Local development defaults to demo login. Configure GOOGLE_CLIENT_ID and
SESSION_SECRET in the environment before deploying with real users.
"""
from __future__ import annotations

import os
import sqlite3
import uuid
import hashlib
import hmac
import base64
import json
import re
import secrets
import smtplib
import threading
import time
from email.message import EmailMessage
from datetime import datetime, timezone, timedelta
from pathlib import Path
from functools import wraps

from urllib.parse import urlsplit

from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from psycopg import IntegrityError as PostgresIntegrityError
except ImportError:  # PostgreSQL driver is needed only when DATABASE_URL is configured.
    class PostgresIntegrityError(Exception):
        pass

import requests
from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, render_template_string, request, session

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_PATH = Path(os.getenv("CITYPULSE_DB_PATH", str(BASE_DIR / "citypulse.db")))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

from calibration import update_service_ema, calculate_dynamic_queue_wait
from ai_service import get_ai_ticket_modifier

_WEAK_SECRET_DEFAULTS = {
    "",
    "citypulse-dev-only-change-this-secret",
    "replace-this-with-a-long-random-secret",
}
_IS_CLOUD_PROD = (
    os.getenv("RENDER", "").lower() == "true"
    or os.getenv("REQUIRE_STRONG_SECRET", "").lower() == "true"
)
_configured_secret = os.getenv("SESSION_SECRET", "").strip()
if _configured_secret in _WEAK_SECRET_DEFAULTS or len(_configured_secret) < 24:
    if _IS_CLOUD_PROD:
        raise RuntimeError(
            "SESSION_SECRET must be set to a strong random value (at least 24 characters) in production."
        )
    # Never fall back to a static repo string that could be used to forge tokens.
    _configured_secret = secrets.token_urlsafe(48)

app = Flask(__name__)
if _IS_CLOUD_PROD or os.getenv("BEHIND_PROXY", "").lower() == "true":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

_default_cookie_secure = "true" if _IS_CLOUD_PROD else "false"
app.config.update(
    SECRET_KEY=_configured_secret,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", _default_cookie_secure).lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    JSON_SORT_KEYS=False,
)
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_ALLOWED_CLIENT_IDS = {
    cid.strip()
    for cid in [
        GOOGLE_CLIENT_ID,
        *os.getenv("GOOGLE_CLIENT_IDS", "").split(","),
        *os.getenv("GOOGLE_ANDROID_CLIENT_ID", "").split(","),
    ]
    if cid.strip()
}
DEMO_LOGIN_ENABLED = os.getenv("ENABLE_DEMO_LOGIN", "true").lower() == "true"
MERCHANT_EMAILS = {email.strip().lower() for email in os.getenv("MERCHANT_EMAILS", "").split(",") if email.strip()}
FCM_PROJECT_ID = os.getenv("FCM_PROJECT_ID", "").strip()
FCM_SERVICE_ACCOUNT_JSON = os.getenv("FCM_SERVICE_ACCOUNT_JSON", "").strip()
FCM_ACCESS_TOKEN = os.getenv("FCM_ACCESS_TOKEN", "").strip()
FCM_SERVER_KEY = os.getenv("FCM_SERVER_KEY", "").strip()
JWT_TTL_SECONDS = 60 * 60 * 24 * 30
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USERNAME).strip()
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() == "true"
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
EMAIL_FROM = os.getenv("EMAIL_FROM", SMTP_FROM or SMTP_USERNAME).strip()
ANDROID_PACKAGE_NAME = os.getenv("ANDROID_PACKAGE_NAME", "com.citypulse.app").strip()
ANDROID_SHA256_FINGERPRINTS = [
    fp.strip().upper()
    for fp in os.getenv("ANDROID_SHA256_FINGERPRINTS", "").split(",")
    if fp.strip()
]


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default)).strip() or default))
    except ValueError:
        return default


def _safe_https_url(raw_url: str | None, fallback: str) -> str:
    candidate = str(raw_url or "").strip()[:500]
    if not candidate:
        return fallback
    parsed = urlsplit(candidate)
    if parsed.scheme == "https" and parsed.netloc:
        return candidate
    return fallback


def _app_version_config() -> dict:
    return {
        "latest_version_code": _env_int("ANDROID_LATEST_VERSION_CODE", 3),
        "latest_version_name": os.getenv("ANDROID_LATEST_VERSION_NAME", "2.0.0").strip()[:40] or "2.0.0",
        "min_supported_version_code": _env_int("ANDROID_MIN_VERSION_CODE", 1),
        "release_notes": os.getenv("ANDROID_UPDATE_NOTES", "").strip()[:500],
        "download_url": _safe_https_url(
            os.getenv("ANDROID_UPDATE_URL"),
            "https://city-pulse-ku3v.onrender.com/download",
        ),
        "apk_url": _safe_https_url(
            os.getenv("ANDROID_APK_DOWNLOAD_URL"),
            "https://github.com/sagarsingh73142-ui/City_Pulse/releases/latest",
        ),
    }


def now_string() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def get_db():
    """Return a SQLite connection locally or a PostgreSQL connection when DATABASE_URL is set."""
    if DATABASE_URL:
        from db import get_postgres_connection
        return get_postgres_connection(DATABASE_URL)
    conn = sqlite3.connect(str(DB_PATH), timeout=8)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 8000")
    return conn


def ensure_schema() -> None:
    """Create the database if needed and migrate existing CityPulse databases."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = get_db()
    try:
        if DATABASE_URL:
            conn.execute("""CREATE TABLE IF NOT EXISTS businesses (
                id BIGSERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                city TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                current_queue INTEGER NOT NULL DEFAULT 0,
                active_counters INTEGER NOT NULL DEFAULT 1,
                owner_user_id TEXT,
                photo_url TEXT
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS services (
                id BIGSERIAL PRIMARY KEY,
                business_id BIGINT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                current_estimated_duration DOUBLE PRECISION NOT NULL DEFAULT 15,
                total_completed_count INTEGER NOT NULL DEFAULT 0
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS queue_tickets (
                id BIGSERIAL PRIMARY KEY,
                business_id BIGINT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                service_id BIGINT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                customer_name TEXT NOT NULL,
                notes TEXT,
                is_walkin SMALLINT NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'waiting',
                ai_duration_modifier DOUBLE PRECISION NOT NULL DEFAULT 0,
                started_at TEXT,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                customer_key TEXT,
                merchant_response TEXT
            )""")
            conn.execute("ALTER TABLE businesses ADD COLUMN IF NOT EXISTS owner_user_id TEXT")
            conn.execute("ALTER TABLE businesses ADD COLUMN IF NOT EXISTS photo_url TEXT")
            conn.execute("ALTER TABLE queue_tickets ADD COLUMN IF NOT EXISTS customer_key TEXT")
            conn.execute("ALTER TABLE queue_tickets ADD COLUMN IF NOT EXISTS merchant_response TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_business_status_created ON queue_tickets(business_id, status, created_at, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_customer_key ON queue_tickets(customer_key, created_at)")
            conn.execute("""CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'customer',
                token_version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )""")
            conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower ON users(LOWER(email))")
            conn.execute("""CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )""")
            conn.execute("ALTER TABLE password_reset_tokens ADD COLUMN IF NOT EXISTS failed_attempts INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_reset_tokens_user ON password_reset_tokens(user_id, expires_at)")
            conn.execute("""CREATE TABLE IF NOT EXISTS revoked_tokens (
                jti TEXT PRIMARY KEY,
                expires_at TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_revoked_tokens_exp ON revoked_tokens(expires_at)")
            conn.execute("""CREATE TABLE IF NOT EXISTS rate_limits (
                bucket TEXT PRIMARY KEY,
                count INTEGER NOT NULL,
                reset_at BIGINT NOT NULL
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS device_tokens (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                customer_key TEXT,
                fcm_token TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL DEFAULT 'android',
                updated_at TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_tokens(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_tokens_customer_key ON device_tokens(customer_key)")
            conn.execute("""CREATE TABLE IF NOT EXISTS reviews (
                id BIGSERIAL PRIMARY KEY,
                business_id BIGINT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                user_id TEXT,
                author_name TEXT NOT NULL,
                rating INTEGER NOT NULL,
                service_name TEXT,
                comment TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_reviews_business_created ON reviews(business_id, created_at, id)")
            count = conn.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
            if count == 0:
                seed = [
                    ("Urban Cut Studio", "Salon", "Raipur", "open", 1),
                    ("Apex Dental Clinic", "Healthcare", "Raipur", "open", 1),
                    ("Metro Auto Workshop", "Automotive", "Bhilai", "busy", 2),
                ]
                service_seed = [
                    ("Standard Haircut", 20), ("Beard Trim & Lineup", 10), ("Hair Color & Styling", 45),
                    ("Dental Consultation", 20), ("Dental Cleaning", 35),
                    ("Quick Repair", 30), ("General Vehicle Service", 50),
                ]
                business_ids = []
                for name, category, city, status, counters in seed:
                    row = conn.execute(
                        "INSERT INTO businesses(name,category,city,status,active_counters) VALUES (?,?,?,?,?) RETURNING id",
                        (name, category, city, status, counters),
                    ).fetchone()
                    business_ids.append(row["id"])
                for business_id, (service_name, duration) in zip(
                    [business_ids[0]] * 3 + [business_ids[1]] * 2 + [business_ids[2]] * 2, service_seed
                ):
                    conn.execute(
                        "INSERT INTO services(business_id,name,current_estimated_duration) VALUES (?,?,?)",
                        (business_id, service_name, duration),
                    )
            conn.commit()
            return

        conn.execute("""CREATE TABLE IF NOT EXISTS businesses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            city TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            current_queue INTEGER NOT NULL DEFAULT 0,
            active_counters INTEGER NOT NULL DEFAULT 1,
            owner_user_id TEXT,
            photo_url TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            current_estimated_duration REAL NOT NULL DEFAULT 15,
            total_completed_count INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (business_id) REFERENCES businesses(id) ON DELETE CASCADE
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS queue_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL,
            service_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            notes TEXT,
            is_walkin INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'waiting',
            ai_duration_modifier REAL NOT NULL DEFAULT 0,
            started_at TEXT,
            completed_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (business_id) REFERENCES businesses(id) ON DELETE CASCADE,
            FOREIGN KEY (service_id) REFERENCES services(id) ON DELETE CASCADE
        )""")
        business_columns = {row[1] for row in conn.execute("PRAGMA table_info(businesses)").fetchall()}
        if "owner_user_id" not in business_columns:
            conn.execute("ALTER TABLE businesses ADD COLUMN owner_user_id TEXT")
        if "photo_url" not in business_columns:
            conn.execute("ALTER TABLE businesses ADD COLUMN photo_url TEXT")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(queue_tickets)").fetchall()}
        if "customer_key" not in columns:
            conn.execute("ALTER TABLE queue_tickets ADD COLUMN customer_key TEXT")
        if "merchant_response" not in columns:
            conn.execute("ALTER TABLE queue_tickets ADD COLUMN merchant_response TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_business_status_created ON queue_tickets(business_id, status, created_at, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_customer_key ON queue_tickets(customer_key, created_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'customer',
            token_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "token_version" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")
        conn.execute("""CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )""")
        reset_columns = {row[1] for row in conn.execute("PRAGMA table_info(password_reset_tokens)").fetchall()}
        if "failed_attempts" not in reset_columns:
            conn.execute("ALTER TABLE password_reset_tokens ADD COLUMN failed_attempts INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reset_tokens_user ON password_reset_tokens(user_id, expires_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS revoked_tokens (
            jti TEXT PRIMARY KEY,
            expires_at TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_revoked_tokens_exp ON revoked_tokens(expires_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS rate_limits (
            bucket TEXT PRIMARY KEY,
            count INTEGER NOT NULL,
            reset_at INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS device_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            customer_key TEXT,
            fcm_token TEXT NOT NULL UNIQUE,
            platform TEXT NOT NULL DEFAULT 'android',
            updated_at TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_device_tokens_user ON device_tokens(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_device_tokens_customer_key ON device_tokens(customer_key)")
        conn.execute("""CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL,
            user_id TEXT,
            author_name TEXT NOT NULL,
            rating INTEGER NOT NULL,
            service_name TEXT,
            comment TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (business_id) REFERENCES businesses(id) ON DELETE CASCADE
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reviews_business_created ON reviews(business_id, created_at, id)")
        count = conn.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
        if count == 0:
            conn.executemany(
                "INSERT INTO businesses(name, category, city, status, active_counters) VALUES (?, ?, ?, ?, ?)",
                [
                    ("Urban Cut Studio", "Salon", "Raipur", "open", 1),
                    ("Apex Dental Clinic", "Healthcare", "Raipur", "open", 1),
                    ("Metro Auto Workshop", "Automotive", "Bhilai", "busy", 2),
                ],
            )
            conn.executemany("INSERT INTO services(business_id, name, current_estimated_duration) VALUES (?, ?, ?)", [
                (1, "Standard Haircut", 20),
                (1, "Beard Trim & Lineup", 10),
                (1, "Hair Color & Styling", 45),
                (2, "Dental Consultation", 20),
                (2, "Dental Cleaning", 35),
                (3, "Quick Repair", 30),
                (3, "General Vehicle Service", 50),
            ])
        conn.commit()
    finally:
        conn.close()


ensure_schema()


TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def issue_auth_token(user: dict, customer_key: str, token_version: int = 1) -> str:
    payload = {
        "user": user,
        "customer_key": customer_key,
        "jti": secrets.token_hex(12),
        "tv": int(token_version),
        "exp": int(time.time()) + TOKEN_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = _b64url_encode(raw)
    sig = hmac.new(app.config["SECRET_KEY"].encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"cp1.{body}.{_b64url_encode(sig)}"


def decode_auth_token(token: str) -> dict | None:
    if not token or not token.startswith("cp1."):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    _, body, sig = parts
    expected = hmac.new(app.config["SECRET_KEY"].encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, _b64url_encode(expected)):
        return None
    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) < int(time.time()):
        return None
    if not isinstance(payload.get("user"), dict):
        return None
    return payload


def _revoke_token_jti(jti: str | None, exp_ts: int | None = None) -> None:
    if not jti:
        return
    exp_dt = datetime.fromtimestamp(int(exp_ts or (time.time() + TOKEN_TTL_SECONDS)), tz=timezone.utc)
    exp_str = exp_dt.replace(tzinfo=None, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    now = now_string()
    conn = get_db()
    try:
        conn.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (now,))
        if DATABASE_URL:
            conn.execute(
                "INSERT INTO revoked_tokens(jti, expires_at) VALUES (?, ?) "
                "ON CONFLICT (jti) DO NOTHING RETURNING jti",
                (jti, exp_str),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO revoked_tokens(jti, expires_at) VALUES (?, ?)",
                (jti, exp_str),
            )
        conn.commit()
    finally:
        conn.close()


def _user_token_version_valid(user: dict, token_tv: int | None) -> bool:
    if user.get("provider") != "password":
        return True
    raw_id = str(user.get("id") or "")
    if not raw_id.startswith("account-"):
        return False
    try:
        numeric_id = int(raw_id.removeprefix("account-"))
    except ValueError:
        return False
    conn = get_db()
    try:
        row = conn.execute("SELECT token_version FROM users WHERE id = ?", (numeric_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return False
    expected_tv = int(row["token_version"] or 1)
    # Legacy tokens without tv default to version 1 until password reset/logout-all bumps tv.
    presented_tv = int(token_tv) if token_tv is not None else 1
    return presented_tv == expected_tv


def _is_payload_active(payload: dict) -> bool:
    jti = payload.get("jti")
    if jti:
        conn = get_db()
        try:
            revoked = conn.execute("SELECT 1 FROM revoked_tokens WHERE jti = ?", (str(jti),)).fetchone()
        finally:
            conn.close()
        if revoked:
            return False
    return _user_token_version_valid(payload.get("user") or {}, payload.get("tv"))


def _bearer_payload() -> dict | None:
    cached = getattr(g, "_citypulse_bearer_payload", None)
    if cached is not None:
        return cached or None
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        g._citypulse_bearer_payload = False
        return None
    token = auth_header[7:].strip()
    payload = decode_auth_token(token)
    if payload and not _is_payload_active(payload):
        payload = None
    g._citypulse_bearer_payload = payload if payload else False
    return payload


def current_user():
    payload = _bearer_payload()
    if payload:
        return payload.get("user")
    sess_user = session.get("user")
    if not isinstance(sess_user, dict):
        return None
    cached_ok = getattr(g, "_citypulse_session_valid", None)
    if cached_ok is None:
        cached_ok = _user_token_version_valid(sess_user, session.get("token_version"))
        if not cached_ok:
            session.clear()
        g._citypulse_session_valid = cached_ok
    return sess_user if cached_ok else None


def _client_ip() -> str:
    return (request.remote_addr or "unknown")[:64]


def _rate_limit_response(scope: str, identifier: str, limit: int, window_seconds: int):
    now_ts = int(time.time())
    bucket = f"{scope}:{hashlib.sha256(identifier.encode('utf-8')).hexdigest()[:32]}"
    conn = get_db()
    try:
        if secrets.randbelow(40) == 0:
            conn.execute("DELETE FROM rate_limits WHERE reset_at < ?", (now_ts,))
        row = conn.execute("SELECT count, reset_at FROM rate_limits WHERE bucket = ?", (bucket,)).fetchone()
        if row is None or int(row["reset_at"]) <= now_ts:
            reset_at = now_ts + window_seconds
            if DATABASE_URL:
                conn.execute(
                    "INSERT INTO rate_limits(bucket, count, reset_at) VALUES (?, 1, ?) "
                    "ON CONFLICT (bucket) DO UPDATE SET count = 1, reset_at = EXCLUDED.reset_at "
                    "RETURNING bucket",
                    (bucket, reset_at),
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO rate_limits(bucket, count, reset_at) VALUES (?, 1, ?)",
                    (bucket, reset_at),
                )
            conn.commit()
            return None
        current_count = int(row["count"])
        if current_count >= limit:
            retry_after = max(1, int(row["reset_at"]) - now_ts)
            resp = jsonify({"error": f"Too many requests. Please wait {retry_after} seconds and try again."})
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            return resp
        conn.execute("UPDATE rate_limits SET count = count + 1 WHERE bucket = ?", (bucket,))
        conn.commit()
        return None
    finally:
        conn.close()


def _merchant_owns_business(user: dict | None, biz) -> bool:
    if not user or not biz:
        return False
    if user.get("provider") == "demo":
        return DEMO_LOGIN_ENABLED and (not biz["owner_user_id"] or int(biz["id"]) == 1)
    return bool(biz["owner_user_id"]) and str(biz["owner_user_id"]) == str(user.get("id"))


@app.before_request
def _security_before_request():
    g.csp_nonce = secrets.token_urlsafe(16)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                return jsonify({"error": "Cross-site requests are not allowed."}), 403
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                parsed = urlsplit(origin)
                if parsed.netloc != request.host:
                    return jsonify({"error": "Cross-origin requests are not allowed."}), 403


@app.after_request
def _security_after_request(response):
    nonce = getattr(g, "csp_nonce", "")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if (response.mimetype or "").startswith("text/html"):
        nonce_src = f"'nonce-{nonce}' " if nonce else ""
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src 'self' {nonce_src}https://accounts.google.com https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://accounts.google.com; "
            "img-src 'self' data: https://images.unsplash.com https://lh3.googleusercontent.com; "
            "connect-src 'self' https://accounts.google.com https://oauth2.googleapis.com; "
            "frame-src https://accounts.google.com; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
    return response


def require_login(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not current_user():
            return jsonify({"error": "Please sign in to continue."}), 401
        return fn(*args, **kwargs)
    return wrapped


def require_merchant(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify({"error": "Please sign in to continue."}), 401
        if user.get("role") != "merchant":
            return jsonify({"error": "Your server session is not authorized for the merchant workspace. Sign out, then sign in with an authorized merchant account."}), 403
        return fn(*args, **kwargs)
    return wrapped


def ensure_customer_key() -> str:
    payload = _bearer_payload()
    if payload and payload.get("customer_key"):
        return str(payload["customer_key"])
    key = session.get("customer_key")
    if not key:
        key = str(uuid.uuid4())
        session["customer_key"] = key
    return key


def _resolve_fcm_v1_token() -> str:
    if FCM_ACCESS_TOKEN:
        return FCM_ACCESS_TOKEN
    if not FCM_SERVICE_ACCOUNT_JSON:
        return ""
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request as GoogleAuthRequest

        raw = FCM_SERVICE_ACCOUNT_JSON.strip()
        if raw.startswith("{"):
            info = json.loads(raw)
            creds = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/firebase.messaging"]
            )
        else:
            creds = service_account.Credentials.from_service_account_file(
                raw, scopes=["https://www.googleapis.com/auth/firebase.messaging"]
            )
        creds.refresh(GoogleAuthRequest())
        return creds.token or ""
    except Exception:
        app.logger.debug("Unable to load FCM v1 service account token", exc_info=True)
        return ""


def _fcm_configured() -> bool:
    return bool((FCM_PROJECT_ID and (FCM_ACCESS_TOKEN or FCM_SERVICE_ACCOUNT_JSON)) or FCM_SERVER_KEY)


def _dispatch_fcm(tokens: list[str], title: str, body: str, data: dict | None = None) -> None:
    if not tokens or not _fcm_configured():
        return

    def _send():
        payload_data = {str(k): str(v) for k, v in (data or {}).items()}
        v1_token = _resolve_fcm_v1_token() if FCM_PROJECT_ID else ""
        for fcm_token in tokens:
            try:
                if FCM_PROJECT_ID and v1_token:
                    requests.post(
                        f"https://fcm.googleapis.com/v1/projects/{FCM_PROJECT_ID}/messages:send",
                        headers={
                            "Authorization": f"Bearer {v1_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "message": {
                                "token": fcm_token,
                                "notification": {"title": title, "body": body},
                                "data": payload_data,
                                "android": {"priority": "HIGH"},
                            }
                        },
                        timeout=5,
                    )
                elif FCM_SERVER_KEY:
                    requests.post(
                        "https://fcm.googleapis.com/fcm/send",
                        headers={
                            "Authorization": f"key={FCM_SERVER_KEY}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "to": fcm_token,
                            "notification": {"title": title, "body": body},
                            "data": payload_data,
                            "priority": "high",
                        },
                        timeout=5,
                    )
            except requests.RequestException:
                app.logger.debug("FCM push dispatch failed", exc_info=True)

    threading.Thread(target=_send, daemon=True).start()


def notify_user_devices(conn, *, user_id: str | None = None, customer_key: str | None = None, title: str, body: str, data: dict | None = None) -> None:
    if not _fcm_configured():
        return
    tokens: list[str] = []
    if user_id:
        rows = conn.execute("SELECT fcm_token FROM device_tokens WHERE user_id = ?", (str(user_id),)).fetchall()
        tokens.extend(r["fcm_token"] for r in rows)
    if customer_key:
        rows = conn.execute("SELECT fcm_token FROM device_tokens WHERE customer_key = ?", (str(customer_key),)).fetchall()
        tokens.extend(r["fcm_token"] for r in rows)
    deduped = list(dict.fromkeys(t for t in tokens if t))
    _dispatch_fcm(deduped, title, body, data)


def ticket_display(ticket: sqlite3.Row | dict) -> dict:
    item = dict(ticket)
    item.pop("customer_key", None)
    item["status_label"] = {
        "pending_confirmation": "Waiting for merchant",
        "waiting": "Confirmed · in queue",
        "in_service": "Your service is in progress",
        "completed": "Completed",
        "declined": "Declined by merchant",
    }.get(item.get("status"), item.get("status", "Unknown").replace("_", " ").title())
    return item


def refresh_business_count(conn: sqlite3.Connection, business_id: int) -> int:
    count = conn.execute("SELECT COUNT(*) FROM queue_tickets WHERE business_id = ? AND status IN ('waiting','in_service')", (business_id,)).fetchone()[0]
    conn.execute("UPDATE businesses SET current_queue = ? WHERE id = ?", (count, business_id))
    return count


def business_exists(conn, business_id):
    return conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()


@app.get("/")
def home():
    return render_template(
        "index.html",
        google_client_id=GOOGLE_CLIENT_ID,
        demo_login_enabled=DEMO_LOGIN_ENABLED,
        csp_nonce=getattr(g, "csp_nonce", ""),
    )


@app.get("/manifest.json")
def pwa_manifest():
    return app.send_static_file("manifest.json"), 200, {"Content-Type": "application/manifest+json; charset=utf-8"}


@app.get("/sw.js")
def pwa_service_worker():
    response = app.make_response(app.send_static_file("sw.js"))
    response.headers["Content-Type"] = "application/javascript; charset=utf-8"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/.well-known/assetlinks.json")
def android_asset_links():
    fingerprints = ANDROID_SHA256_FINGERPRINTS or ["REPLACE_WITH_YOUR_ANDROID_SIGNING_KEY_SHA256_FINGERPRINT"]
    return jsonify([
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": ANDROID_PACKAGE_NAME,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
    ]), 200


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "CityPulse"}), 200


@app.get("/api/config")
def api_config():
    return jsonify({
        "google_client_id": GOOGLE_CLIENT_ID,
        "google_enabled": bool(GOOGLE_ALLOWED_CLIENT_IDS),
        "demo_login_enabled": DEMO_LOGIN_ENABLED,
    })


@app.get("/api/app-version")
def api_app_version():
    cfg = _app_version_config()
    return jsonify({
        "latest_version_code": cfg["latest_version_code"],
        "latest_version_name": cfg["latest_version_name"],
        "min_supported_version_code": cfg["min_supported_version_code"],
        "download_url": cfg["download_url"],
        "release_notes": cfg["release_notes"],
    }), 200


@app.get("/download")
def download_android_apk():
    cfg = _app_version_config()
    return render_template_string(
        """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Download CityPulse Android App</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      padding: 20px; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: radial-gradient(circle at top right, #182b57, #060b16 62%);
      color: #f8fafc;
    }
    .card {
      width: 100%; max-width: 440px; padding: 28px 24px; border-radius: 20px;
      background: rgba(15, 23, 42, 0.88); border: 1px solid rgba(148, 163, 184, 0.22);
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }
    .badge {
      display: inline-block; padding: 5px 12px; border-radius: 999px; font-size: 12px;
      font-weight: 700; letter-spacing: 0.04em; background: rgba(59, 130, 246, 0.18);
      color: #93c5fd; border: 1px solid rgba(96, 165, 250, 0.35);
    }
    h1 { margin: 14px 0 8px; font-size: 26px; }
    p { margin: 0 0 16px; color: #cbd5e1; line-height: 1.5; font-size: 15px; }
    .notes {
      padding: 12px 14px; border-radius: 12px; background: rgba(30, 41, 59, 0.75);
      border: 1px solid rgba(148, 163, 184, 0.16); color: #e2e8f0; font-size: 14px;
      margin-bottom: 18px;
    }
    .btn {
      display: block; width: 100%; text-align: center; text-decoration: none;
      padding: 14px 18px; border-radius: 12px; font-weight: 700; font-size: 15px;
      color: #ffffff; background: linear-gradient(135deg, #3b82f6, #6366f1);
      margin-bottom: 10px;
    }
    .btn-secondary {
      background: transparent; border: 1px solid rgba(148, 163, 184, 0.35); color: #cbd5e1;
    }
    .steps { margin: 16px 0 0; padding-left: 18px; color: #94a3b8; font-size: 13px; line-height: 1.6; }
  </style>
</head>
<body>
  <main class="card">
    <span class="badge">CITYPULSE ANDROID · v{{ version_name }} (BUILD {{ version_code }})</span>
    <h1>Install or Update CityPulse</h1>
    <p>Get the latest signed CityPulse APK straight from Chrome. Updates install right over your existing app without losing your account.</p>
    {% if release_notes %}
    <div class="notes"><strong>What's new:</strong> {{ release_notes }}</div>
    {% endif %}
    <a class="btn" href="{{ apk_url }}">Download CityPulse APK →</a>
    <a class="btn btn-secondary" href="/">Open Web App Instead</a>
    <ol class="steps">
      <li>Tap <strong>Download CityPulse APK</strong> above.</li>
      <li>Open the downloaded <code>.apk</code> file from Chrome's download bar.</li>
      <li>If asked, allow installs from Chrome once and tap <strong>Install / Update</strong>.</li>
    </ol>
  </main>
</body>
</html>""",
        version_name=cfg["latest_version_name"],
        version_code=cfg["latest_version_code"],
        release_notes=cfg["release_notes"],
        apk_url=cfg["apk_url"],
    ), 200


@app.get("/api/me")
def api_me():
    user = current_user()
    if not user:
        return jsonify({"authenticated": False, "google_enabled": bool(GOOGLE_ALLOWED_CLIENT_IDS), "demo_login_enabled": DEMO_LOGIN_ENABLED})
    return jsonify({"authenticated": True, "user": user, "google_enabled": bool(GOOGLE_ALLOWED_CLIENT_IDS), "demo_login_enabled": DEMO_LOGIN_ENABLED})


@app.post("/api/auth/guest")
def auth_guest():
    """Local/demo login. This is intentionally not a password-authenticated account."""
    if not DEMO_LOGIN_ENABLED:
        return jsonify({"error": "Demo login is disabled. Please use Google sign-in or an account."}), 403
    limited = _rate_limit_response("guest", _client_ip(), 20, 600)
    if limited:
        return limited
    data = request.get_json(silent=True) or {}
    role = data.get("role", "customer")
    if role not in ("customer", "merchant"):
        return jsonify({"error": "Invalid demo role."}), 400
    supplied_name = str(data.get("name") or "").strip()[:100]
    default_name = "Demo Customer" if role == "customer" else "CityPulse Merchant"
    display_name = supplied_name or default_name
    session.clear()
    session.permanent = bool(data.get("remember", True))
    customer_key = str(uuid.uuid4())
    user_payload = {
        "id": f"demo-{role}-{uuid.uuid4().hex[:8]}",
        "name": display_name,
        "email": None,
        "picture": None,
        "provider": "demo",
        "role": role,
    }
    session["customer_key"] = customer_key
    session["user"] = user_payload
    return jsonify({
        "authenticated": True,
        "user": user_payload,
        "token": issue_auth_token(user_payload, customer_key),
    }), 200


@app.post("/api/auth/register")
def auth_register():
    """Register a customer or create a merchant account with its business profile."""
    limited = _rate_limit_response("register_ip", _client_ip(), 10, 900)
    if limited:
        return limited
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:100]
    email = str(data.get("email") or "").strip().lower()[:254]
    password = str(data.get("password") or "")
    role = str(data.get("role") or "customer")
    if len(name) < 2:
        return jsonify({"error": "Please enter your full name."}), 400
    if "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        return jsonify({"error": "Enter a valid email address."}), 400
    if len(password) < 8:
        return jsonify({"error": "Use a password with at least 8 characters."}), 400
    if role not in ("customer", "merchant"):
        return jsonify({"error": "Choose a valid account type."}), 400
    business_name = str(data.get("business_name") or "").strip()[:120]
    city = str(data.get("city") or "").strip()[:80]
    category = str(data.get("category") or "").strip()[:80]
    services = [str(x).strip()[:100] for x in (data.get("services") or []) if str(x).strip()][:20]
    if role == "merchant" and (len(business_name) < 2 or len(city) < 2 or not category or not services):
        return jsonify({"error": "Enter your business name, city, category and at least one service."}), 400
    photo_url, photo_err = _validate_shop_photo(data.get("photo_url")) if role == "merchant" else (None, None)
    if photo_err:
        return jsonify({"error": photo_err}), 400
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO users(name,email,password_hash,role,created_at) VALUES (?,?,?,?,?)" + (" RETURNING id" if DATABASE_URL else ""),
            (name, email, generate_password_hash(password), role, now_string()),
        )
        user_id = cur.fetchone()["id"] if DATABASE_URL else cur.lastrowid
        user_key = f"account-{user_id}"
        if role == "merchant":
            business_cur = conn.execute(
                "INSERT INTO businesses(name,category,city,status,owner_user_id,photo_url) VALUES (?,?,?,'open',?,?)" + (" RETURNING id" if DATABASE_URL else ""),
                (business_name, category, city, user_key, photo_url),
            )
            business_id = business_cur.fetchone()["id"] if DATABASE_URL else business_cur.lastrowid
            conn.executemany(
                "INSERT INTO services(business_id,name,current_estimated_duration) VALUES (?,?,15)",
                [(business_id, item) for item in services],
            )
        conn.commit()
    except (sqlite3.IntegrityError, PostgresIntegrityError):
        conn.rollback(); conn.close()
        return jsonify({"error": "An account with this email already exists. Please sign in."}), 409
    conn.close()
    session.clear()
    session.permanent = bool(data.get("remember", True))
    user_payload = {
        "id": user_key, "name": name, "email": email,
        "picture": None, "provider": "password", "role": role
    }
    session["customer_key"] = user_key
    session["user"] = user_payload
    session["token_version"] = 1
    return jsonify({
        "authenticated": True,
        "user": user_payload,
        "token": issue_auth_token(user_payload, user_key, token_version=1),
    }), 201


@app.post("/api/auth/login")
def auth_password_login():
    ip = _client_ip()
    limited_ip = _rate_limit_response("login_ip", ip, 30, 600)
    if limited_ip:
        return limited_ip
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()[:254]
    password = str(data.get("password") or "")
    requested_role = data.get("role", "customer")
    if requested_role not in ("customer", "merchant"):
        return jsonify({"error": "Invalid account type."}), 400
    if email:
        limited_acct = _rate_limit_response("login_acct", f"{ip}:{email}", 10, 600)
        if limited_acct:
            return limited_acct
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email,)).fetchone()
    conn.close()
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "The email or password is incorrect."}), 401
    if requested_role != row["role"]:
        return jsonify({"error": "This account is not authorized for the selected workspace. Merchants must be authorized by the CityPulse administrator."}), 403
    session.clear()
    session.permanent = bool(data.get("remember", True))
    customer_key = f"account-{row['id']}"
    token_version = int(row["token_version"] or 1)
    user_payload = {
        "id": customer_key, "name": row["name"],
        "email": row["email"], "picture": None, "provider": "password",
        "role": row["role"]
    }
    session["customer_key"] = customer_key
    session["user"] = user_payload
    session["token_version"] = token_version
    return jsonify({
        "authenticated": True,
        "user": user_payload,
        "token": issue_auth_token(user_payload, customer_key, token_version=token_version),
    }), 200


MAX_RESET_CODE_ATTEMPTS = 5


def _reset_code_hash(email: str, code: str) -> str:
    msg = f"{email.strip().lower()}:{code.strip()}".encode("utf-8")
    return hmac.new(app.config["SECRET_KEY"].encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _email_delivery_configured() -> bool:
    sender = EMAIL_FROM or SMTP_FROM or SMTP_USERNAME
    if BREVO_API_KEY and sender:
        return True
    if RESEND_API_KEY and sender:
        return True
    return bool(SMTP_HOST and (SMTP_FROM or SMTP_USERNAME))


def _send_reset_email(recipient: str, code: str) -> None:
    sender = EMAIL_FROM or SMTP_FROM or SMTP_USERNAME
    subject = "Your CityPulse password reset code"
    body_text = (
        "We received a request to reset your CityPulse password.\n\n"
        f"Your 6-digit verification code is: {code}\n\n"
        "Enter this code in CityPulse within 15 minutes to choose a new password. "
        "If you did not request this, ignore this email."
    )
    if BREVO_API_KEY and sender:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": BREVO_API_KEY,
                "Content-Type": "application/json",
                "accept": "application/json",
            },
            json={
                "sender": {"name": "CityPulse", "email": sender},
                "to": [{"email": recipient}],
                "subject": subject,
                "textContent": body_text,
            },
            timeout=10,
        )
        if resp.status_code not in (200, 201, 202):
            raise RuntimeError(f"Brevo API error ({resp.status_code}): {resp.text[:200]}")
        return
    if RESEND_API_KEY and sender:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "from": f"CityPulse <{sender}>",
                "to": [recipient],
                "subject": subject,
                "text": body_text,
            },
            timeout=10,
        )
        if resp.status_code not in (200, 201, 202):
            raise RuntimeError(f"Resend API error ({resp.status_code}): {resp.text[:200]}")
        return
    if not (SMTP_HOST and sender):
        raise RuntimeError("Password reset email is not configured. Set BREVO_API_KEY/RESEND_API_KEY or SMTP settings.")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body_text)
    if SMTP_USE_SSL:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(message)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(message)


@app.post("/api/auth/forgot-password")
def auth_forgot_password():
    ip = _client_ip()
    limited_ip = _rate_limit_response("forgot_ip", ip, 15, 900)
    if limited_ip:
        return limited_ip
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()[:254]
    if "@" not in email:
        return jsonify({"error": "Enter a valid email address."}), 400
    limited_email = _rate_limit_response("forgot_acct", f"{ip}:{email}", 5, 900)
    if limited_email:
        return limited_email
    if not _email_delivery_configured():
        return jsonify({"error": "Password reset email is not configured yet. Configure BREVO_API_KEY (or SMTP settings) in Render Environment."}), 503
    conn = get_db()
    row = conn.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (email,)).fetchone()
    if row:
        now = now_string()
        code = f"{secrets.randbelow(1_000_000):06d}"
        token_hash = _reset_code_hash(email, code)
        expires = (datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE password_reset_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (now, row["id"]))
        conn.execute("INSERT INTO password_reset_tokens(user_id,token_hash,expires_at,created_at) VALUES (?,?,?,?)", (row["id"], token_hash, expires, now))
        conn.commit()
        try:
            _send_reset_email(email, code)
        except (OSError, smtplib.SMTPException, RuntimeError, requests.RequestException):
            app.logger.exception("Unable to send CityPulse password reset email")
            conn.close()
            return jsonify({"error": "Could not send the verification code email. Check your email API or SMTP settings."}), 502
    conn.close()
    # Same response whether or not the email exists to reduce account enumeration.
    return jsonify({"message": "If an account exists for that email, a 6-digit verification code has been sent."}), 200


@app.post("/api/auth/reset-password")
def auth_reset_password():
    ip = _client_ip()
    limited_ip = _rate_limit_response("reset_ip", ip, 20, 900)
    if limited_ip:
        return limited_ip
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()[:254]
    code = str(data.get("code") or data.get("token") or "").strip()
    password = str(data.get("password") or "")
    if "@" not in email:
        return jsonify({"error": "Enter a valid email address."}), 400
    limited_acct = _rate_limit_response("reset_acct", f"{ip}:{email}", 10, 900)
    if limited_acct:
        return limited_acct
    if not code.isdigit() or len(code) != 6:
        return jsonify({"error": "Enter the 6-digit verification code sent to your email."}), 400
    if len(password) < 8:
        return jsonify({"error": "Use a password with at least 8 characters."}), 400
    token_hash = _reset_code_hash(email, code)
    now = now_string()
    conn = get_db()
    row = conn.execute("""
        SELECT rt.id AS reset_id, u.id AS user_id FROM password_reset_tokens rt
        JOIN users u ON u.id = rt.user_id
        WHERE LOWER(u.email) = LOWER(?) AND rt.token_hash = ?
          AND rt.used_at IS NULL AND rt.expires_at >= ?
        ORDER BY rt.id DESC LIMIT 1
    """, (email, token_hash, now)).fetchone()
    if not row:
        active_token = conn.execute("""
            SELECT rt.id AS reset_id, rt.failed_attempts FROM password_reset_tokens rt
            JOIN users u ON u.id = rt.user_id
            WHERE LOWER(u.email) = LOWER(?) AND rt.used_at IS NULL AND rt.expires_at >= ?
            ORDER BY rt.id DESC LIMIT 1
        """, (email, now)).fetchone()
        if active_token:
            next_attempts = int(active_token["failed_attempts"] or 0) + 1
            if next_attempts >= MAX_RESET_CODE_ATTEMPTS:
                conn.execute(
                    "UPDATE password_reset_tokens SET failed_attempts = ?, used_at = ? WHERE id = ?",
                    (next_attempts, now, active_token["reset_id"]),
                )
                conn.commit()
                conn.close()
                return jsonify({"error": "Too many incorrect attempts. Please request a new verification code."}), 429
            conn.execute(
                "UPDATE password_reset_tokens SET failed_attempts = ? WHERE id = ?",
                (next_attempts, active_token["reset_id"]),
            )
            conn.commit()
        conn.close()
        return jsonify({"error": "That verification code is invalid or has expired. Please check it or request a new code."}), 400
    # Invalidate every active token & cookie session on password change.
    conn.execute(
        "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
        (generate_password_hash(password), row["user_id"]),
    )
    conn.execute("UPDATE password_reset_tokens SET used_at = ? WHERE id = ?", (now, row["reset_id"]))
    conn.commit()
    conn.close()
    session.clear()
    return jsonify({"message": "Password reset successfully. You can now sign in."}), 200


@app.post("/api/auth/google")
def auth_google():
    limited = _rate_limit_response("google_ip", _client_ip(), 20, 600)
    if limited:
        return limited
    if not GOOGLE_ALLOWED_CLIENT_IDS:
        return jsonify({"error": "Google sign-in has not been configured yet. Add GOOGLE_CLIENT_ID to your .env file."}), 503
    data = request.get_json(silent=True) or {}
    credential = data.get("credential")
    if not credential or not isinstance(credential, str):
        return jsonify({"error": "Google did not return a sign-in credential."}), 400
    try:
        # Google verifies the signature and expiration on this HTTPS endpoint;
        # we independently check that the token was issued to this application.
        verify_response = requests.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": credential}, timeout=5,
        )
        if verify_response.status_code != 200:
            return jsonify({"error": "Google could not verify this sign-in. Please try again."}), 401
        profile = verify_response.json()
        valid_iss = profile.get("iss") in (None, "accounts.google.com", "https://accounts.google.com")
        if not valid_iss or profile.get("aud") not in GOOGLE_ALLOWED_CLIENT_IDS or profile.get("email_verified") not in (True, "true") or not profile.get("sub"):
            return jsonify({"error": "Google sign-in verification failed for this application."}), 401
        requested_role = data.get("role", "customer")
        if requested_role not in ("customer", "merchant"):
            return jsonify({"error": "Invalid role selection."}), 400
        if requested_role == "merchant" and (profile.get("email") or "").lower() not in MERCHANT_EMAILS:
            return jsonify({"error": "This Google account is not enabled for merchant access yet."}), 403
        session.clear()
        session.permanent = bool(data.get("remember", True))
        customer_key = f"google:{profile['sub']}"
        user_payload = {
            "id": profile["sub"],
            "name": profile.get("name") or profile.get("email", "CityPulse User").split("@")[0],
            "email": profile.get("email"),
            "picture": profile.get("picture"),
            "provider": "google",
            "role": requested_role,
        }
        session["customer_key"] = customer_key
        session["user"] = user_payload
        return jsonify({
            "authenticated": True,
            "user": user_payload,
            "token": issue_auth_token(user_payload, customer_key),
        }), 200
    except requests.RequestException:
        app.logger.exception("Google token verification request failed")
        return jsonify({"error": "Could not reach Google to verify sign-in. Try again."}), 502


@app.put("/api/auth/role")
@require_login
def auth_role():
    data = request.get_json(silent=True) or {}
    role = data.get("role")
    if role not in ("customer", "merchant"):
        return jsonify({"error": "Invalid account view."}), 400
    existing_user = current_user() or {}
    if role == "merchant":
        provider = existing_user.get("provider")
        if provider == "demo":
            if not DEMO_LOGIN_ENABLED:
                return jsonify({"error": "Demo merchant access is disabled."}), 403
        elif provider == "google":
            if (existing_user.get("email") or "").lower() not in MERCHANT_EMAILS:
                return jsonify({"error": "This Google account is not enabled for merchant access yet."}), 403
        elif provider == "password":
            conn = get_db()
            row = conn.execute("SELECT role FROM users WHERE id = ?", (str(existing_user.get("id", "")).removeprefix("account-"),)).fetchone()
            conn.close()
            if not row or row["role"] != "merchant":
                return jsonify({"error": "This account is not registered as a merchant."}), 403
        else:
            return jsonify({"error": "This account is not authorized for merchant access."}), 403
    user = dict(existing_user)
    user["role"] = role
    customer_key = ensure_customer_key()
    token_version = 1
    if user.get("provider") == "password":
        conn = get_db()
        tv_row = conn.execute(
            "SELECT token_version FROM users WHERE id = ?",
            (str(user.get("id", "")).removeprefix("account-"),),
        ).fetchone()
        conn.close()
        if tv_row:
            token_version = int(tv_row["token_version"] or 1)
    payload = _bearer_payload()
    if payload:
        _revoke_token_jti(payload.get("jti"), payload.get("exp"))
    if session.get("user"):
        session["user"] = user
        session["token_version"] = token_version
    return jsonify({"user": user, "token": issue_auth_token(user, customer_key, token_version=token_version)}), 200


@app.post("/api/auth/logout")
def auth_logout():
    data = request.get_json(silent=True) or {}
    fcm_token = str(data.get("fcm_token") or data.get("token") or "").strip()[:512]
    if fcm_token:
        conn = get_db()
        conn.execute("DELETE FROM device_tokens WHERE fcm_token = ?", (fcm_token,))
        conn.commit()
        conn.close()
    payload = _bearer_payload()
    if payload:
        _revoke_token_jti(payload.get("jti"), payload.get("exp"))
    session.clear()
    return jsonify({"ok": True}), 200


@app.post("/api/auth/logout-all")
@require_login
def auth_logout_all():
    user = current_user() or {}
    payload = _bearer_payload()
    if payload:
        _revoke_token_jti(payload.get("jti"), payload.get("exp"))
    if user.get("provider") == "password":
        raw_id = str(user.get("id") or "")
        if raw_id.startswith("account-"):
            conn = get_db()
            conn.execute(
                "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
                (raw_id.removeprefix("account-"),),
            )
            conn.commit()
            conn.close()
    session.clear()
    return jsonify({"ok": True, "message": "Signed out from all active sessions."}), 200


@app.post("/api/devices/register")
@require_login
def register_device():
    data = request.get_json(silent=True) or {}
    fcm_token = str(data.get("fcm_token") or data.get("token") or "").strip()[:512]
    platform = str(data.get("platform") or "android").strip().lower()[:20] or "android"
    if not fcm_token:
        return jsonify({"error": "Device push token is required."}), 400
    user = current_user() or {}
    user_id = str(user.get("id") or "")
    customer_key = ensure_customer_key()
    now = now_string()
    conn = get_db()
    existing = conn.execute("SELECT id FROM device_tokens WHERE fcm_token = ?", (fcm_token,)).fetchone()
    if existing:
        conn.execute(
            "UPDATE device_tokens SET user_id = ?, customer_key = ?, platform = ?, updated_at = ? WHERE fcm_token = ?",
            (user_id, customer_key, platform, now, fcm_token),
        )
    else:
        conn.execute(
            "INSERT INTO device_tokens(user_id, customer_key, fcm_token, platform, updated_at) VALUES (?,?,?,?,?)",
            (user_id, customer_key, fcm_token, platform, now),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True}), 200


@app.delete("/api/devices/register")
@require_login
def unregister_device():
    data = request.get_json(silent=True) or {}
    fcm_token = str(data.get("fcm_token") or data.get("token") or "").strip()[:512]
    user = current_user() or {}
    conn = get_db()
    if fcm_token:
        conn.execute("DELETE FROM device_tokens WHERE fcm_token = ?", (fcm_token,))
    else:
        conn.execute("DELETE FROM device_tokens WHERE user_id = ?", (str(user.get("id") or ""),))
    conn.commit()
    conn.close()
    return jsonify({"ok": True}), 200


_DATA_IMAGE_RE = re.compile(r"^data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=]+)$", re.IGNORECASE)
MAX_SHOP_PHOTO_DATA_LEN = 650_000


def _validate_shop_photo(raw_photo) -> tuple[str | None, str | None]:
    """Validate and normalize an uploaded shop photo (data URI or HTTPS URL)."""
    if raw_photo is None:
        return None, None
    cleaned = str(raw_photo).strip()
    if not cleaned:
        return None, None
    if cleaned.lower().startswith("data:"):
        if len(cleaned) > MAX_SHOP_PHOTO_DATA_LEN:
            return None, "Shop photo is too large. Please choose a smaller image (under 450 KB)."
        m = _DATA_IMAGE_RE.match(cleaned)
        if not m:
            return None, "Only JPEG, PNG, or WebP shop photos are supported."
        try:
            base64.b64decode(m.group(2), validate=True)
        except ValueError:
            return None, "Uploaded shop photo is corrupted."
        return cleaned, None
    if len(cleaned) > 1000:
        return None, "Photo URL is too long."
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        return None, "Shop photo URL must start with https://."
    return cleaned, None


def _business_rating_summary(conn, business_id: int) -> tuple[float | None, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt, AVG(rating) AS avg_r FROM reviews WHERE business_id = ?",
        (business_id,),
    ).fetchone()
    if not row:
        return None, 0
    cnt = int(row["cnt"] or 0)
    avg_val = round(float(row["avg_r"]), 1) if cnt > 0 and row["avg_r"] is not None else None
    return avg_val, cnt


@app.get("/api/businesses")
def api_get_businesses():
    city = (request.args.get("city") or "").strip()
    category = (request.args.get("category") or "").strip()
    search_query = (request.args.get("q") or "").strip().lower()
    conn = get_db()
    query = "SELECT * FROM businesses WHERE 1=1"
    params = []
    if city:
        query += " AND LOWER(city) = LOWER(?)"
        params.append(city)
    if category:
        query += " AND LOWER(category) = LOWER(?)"
        params.append(category)
    rows = conn.execute(query + " ORDER BY name", params).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        item.pop("owner_user_id", None)
        services = conn.execute("SELECT id, name, current_estimated_duration FROM services WHERE business_id = ? ORDER BY id", (row["id"],)).fetchall()
        service_list = [dict(s) for s in services]
        if search_query:
            haystack = " ".join([
                str(item.get("name") or ""),
                str(item.get("category") or ""),
                str(item.get("city") or ""),
                *[str(s.get("name") or "") for s in service_list],
            ]).lower()
            if search_query not in haystack:
                continue
        item["current_queue"] = conn.execute(
            "SELECT COUNT(*) FROM queue_tickets WHERE business_id = ? AND status IN ('waiting','in_service')", (row["id"],)
        ).fetchone()[0]
        item["services"] = service_list
        item["wait_stats"] = calculate_dynamic_queue_wait(row["id"])
        avg_rating, review_count = _business_rating_summary(conn, row["id"])
        item["avg_rating"] = avg_rating
        item["review_count"] = review_count
        results.append(item)
    conn.close()
    return jsonify(results), 200


@app.get("/api/my-business")
@require_merchant
def my_business():
    user = current_user() or {}
    conn = get_db()
    if str(user.get("provider")) == "demo":
        row = business_exists(conn, 1)
    else:
        row = conn.execute("SELECT * FROM businesses WHERE owner_user_id = ?", (str(user.get("id")),)).fetchone()
    if not row:
        conn.close()
        return jsonify({"business": None, "services": []}), 200
    services = conn.execute("SELECT id,name,current_estimated_duration FROM services WHERE business_id = ? ORDER BY id", (row["id"],)).fetchall()
    business_data = dict(row)
    business_data.pop("owner_user_id", None)
    avg_rating, review_count = _business_rating_summary(conn, row["id"])
    business_data["avg_rating"] = avg_rating
    business_data["review_count"] = review_count
    result = {"business": business_data, "services": [dict(item) for item in services]}
    conn.close()
    return jsonify(result), 200


@app.post("/api/my-business")
@require_merchant
def create_my_business():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:120]
    city = str(data.get("city") or "").strip()[:80]
    category = str(data.get("category") or "").strip()[:80]
    services = [str(x).strip()[:100] for x in (data.get("services") or []) if str(x).strip()][:20]
    if len(name) < 2 or len(city) < 2 or not category or not services:
        return jsonify({"error": "Enter a business name, city, category and at least one service."}), 400
    photo_url, photo_err = _validate_shop_photo(data.get("photo_url"))
    if photo_err:
        return jsonify({"error": photo_err}), 400
    user = current_user() or {}
    if user.get("provider") == "demo":
        return jsonify({"error": "Demo merchants use the sample business. Create a merchant account to register a separate business."}), 403
    conn = get_db()
    existing = conn.execute("SELECT id FROM businesses WHERE owner_user_id = ?", (str(user.get("id")),)).fetchone()
    if existing:
        conn.close(); return jsonify({"error": "A business is already registered to this account."}), 409
    cur = conn.execute(
        "INSERT INTO businesses(name,category,city,status,owner_user_id,photo_url) VALUES (?,?,?,'open',?,?)" + (" RETURNING id" if DATABASE_URL else ""),
        (name, category, city, str(user.get("id")), photo_url),
    )
    business_id = cur.fetchone()["id"] if DATABASE_URL else cur.lastrowid
    conn.executemany("INSERT INTO services(business_id,name,current_estimated_duration) VALUES (?,?,15)", [(business_id, item) for item in services])
    conn.commit(); conn.close()
    return jsonify({"message": "Your business profile is ready.", "business_id": business_id}), 201


@app.post("/api/my-business/photo")
@require_merchant
def update_my_business_photo():
    data = request.get_json(silent=True) or {}
    photo_url, photo_err = _validate_shop_photo(data.get("photo_url"))
    if photo_err:
        return jsonify({"error": photo_err}), 400
    if not photo_url:
        return jsonify({"error": "Please select a shop photo to upload."}), 400
    user = current_user() or {}
    conn = get_db()
    if str(user.get("provider")) == "demo":
        row = business_exists(conn, 1)
    else:
        row = conn.execute("SELECT * FROM businesses WHERE owner_user_id = ?", (str(user.get("id")),)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Business not found."}), 404
    if not _merchant_owns_business(user, row):
        conn.close()
        return jsonify({"error": "You can only update your own business photo."}), 403
    conn.execute("UPDATE businesses SET photo_url = ? WHERE id = ?", (photo_url, row["id"]))
    conn.commit()
    conn.close()
    return jsonify({"message": "Shop photo updated.", "photo_url": photo_url, "business_id": row["id"]}), 200


def _owned_merchant_business(conn, user: dict):
    if str(user.get("provider")) == "demo":
        row = business_exists(conn, 1)
    else:
        row = conn.execute("SELECT * FROM businesses WHERE owner_user_id = ?", (str(user.get("id")),)).fetchone()
    if not row:
        return None, (jsonify({"error": "Business not found."}), 404)
    if not _merchant_owns_business(user, row):
        return None, (jsonify({"error": "You can only manage your own business."}), 403)
    return row, None


@app.post("/api/my-business/services")
@require_merchant
def add_my_business_service():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:100]
    if len(name) < 2:
        return jsonify({"error": "Enter a service name (at least 2 characters)."}), 400
    try:
        duration = float(data.get("duration", 15))
    except (TypeError, ValueError):
        duration = 15.0
    if duration < 1 or duration > 240:
        return jsonify({"error": "Estimated duration must be between 1 and 240 minutes."}), 400

    user = current_user() or {}
    conn = get_db()
    row, err_resp = _owned_merchant_business(conn, user)
    if err_resp:
        conn.close()
        return err_resp

    existing = conn.execute(
        "SELECT id FROM services WHERE business_id = ? AND LOWER(name) = LOWER(?)",
        (row["id"], name),
    ).fetchone()
    if existing:
        conn.close()
        return jsonify({"error": "That service already exists for your business."}), 409

    cur = conn.execute(
        "INSERT INTO services(business_id, name, current_estimated_duration) VALUES (?, ?, ?)"
        + (" RETURNING id" if DATABASE_URL else ""),
        (row["id"], name, round(duration, 1)),
    )
    service_id = cur.fetchone()["id"] if DATABASE_URL else cur.lastrowid
    conn.commit()
    services = conn.execute(
        "SELECT id, name, current_estimated_duration FROM services WHERE business_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()
    created = next((dict(s) for s in services if s["id"] == service_id), {"id": service_id, "name": name, "current_estimated_duration": round(duration, 1)})
    conn.close()
    return jsonify({
        "message": f"Added service '{name}'.",
        "service": created,
        "services": [dict(s) for s in services],
    }), 201


@app.delete("/api/my-business/services/<int:service_id>")
@require_merchant
def delete_my_business_service(service_id):
    user = current_user() or {}
    conn = get_db()
    row, err_resp = _owned_merchant_business(conn, user)
    if err_resp:
        conn.close()
        return err_resp

    target = conn.execute(
        "SELECT id, name FROM services WHERE id = ? AND business_id = ?",
        (service_id, row["id"]),
    ).fetchone()
    if not target:
        conn.close()
        return jsonify({"error": "Service not found."}), 404

    total_services = conn.execute(
        "SELECT COUNT(*) FROM services WHERE business_id = ?",
        (row["id"],),
    ).fetchone()[0]
    if total_services <= 1:
        conn.close()
        return jsonify({"error": "Keep at least one service active for your business."}), 409

    active_tickets = conn.execute(
        "SELECT COUNT(*) FROM queue_tickets WHERE service_id = ? AND status IN ('pending_confirmation', 'waiting', 'in_service')",
        (service_id,),
    ).fetchone()[0]
    if active_tickets > 0:
        conn.close()
        return jsonify({"error": "Complete or clear active bookings for this service before removing it."}), 409

    conn.execute("DELETE FROM services WHERE id = ? AND business_id = ?", (service_id, row["id"]))
    conn.commit()
    services = conn.execute(
        "SELECT id, name, current_estimated_duration FROM services WHERE business_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()
    conn.close()
    return jsonify({"message": f"Removed '{target['name']}'.", "services": [dict(s) for s in services]}), 200


@app.get("/api/businesses/<int:business_id>/reviews")
def get_business_reviews(business_id):
    conn = get_db()
    biz = business_exists(conn, business_id)
    if not biz:
        conn.close()
        return jsonify({"error": "Business not found."}), 404
    rows = conn.execute("""
        SELECT id, business_id, author_name, rating, service_name, comment, created_at
        FROM reviews
        WHERE business_id = ?
        ORDER BY id DESC
        LIMIT 50
    """, (business_id,)).fetchall()
    avg_rating, review_count = _business_rating_summary(conn, business_id)
    conn.close()
    return jsonify({
        "business_id": business_id,
        "avg_rating": avg_rating,
        "review_count": review_count,
        "reviews": [dict(r) for r in rows],
    }), 200


@app.post("/api/businesses/<int:business_id>/reviews")
@require_login
def add_business_review(business_id):
    limited = _rate_limit_response("add_review", f"{_client_ip()}:{ensure_customer_key()}", 20, 900)
    if limited:
        return limited
    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating", 0))
    except (TypeError, ValueError):
        rating = 0
    if rating < 1 or rating > 5:
        return jsonify({"error": "Choose a star rating from 1 to 5."}), 400
    comment = str(data.get("comment") or "").strip()[:600]
    if len(comment) < 2:
        return jsonify({"error": "Please write a short review before posting."}), 400
    service_name = str(data.get("service_name") or "").strip()[:100] or "General Visit"
    conn = get_db()
    biz = business_exists(conn, business_id)
    if not biz:
        conn.close()
        return jsonify({"error": "Business not found."}), 404
    user = current_user() or {}
    author_name = (str(user.get("name") or "").strip()[:80]) or "CityPulse Customer"
    created_at = now_string()
    cur = conn.execute(
        """
        INSERT INTO reviews(business_id, user_id, author_name, rating, service_name, comment, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """ + (" RETURNING id" if DATABASE_URL else ""),
        (business_id, str(user.get("id") or ""), author_name, rating, service_name, comment, created_at),
    )
    review_id = cur.fetchone()["id"] if DATABASE_URL else cur.lastrowid
    conn.commit()
    avg_rating, review_count = _business_rating_summary(conn, business_id)
    conn.close()
    review_obj = {
        "id": review_id,
        "business_id": business_id,
        "author_name": author_name,
        "rating": rating,
        "service_name": service_name,
        "comment": comment,
        "created_at": created_at,
    }
    return jsonify({
        "message": f"Review posted ({rating}★)!",
        "review": review_obj,
        "avg_rating": avg_rating,
        "review_count": review_count,
    }), 201


@app.get("/api/businesses/<int:business_id>/queue")
@require_merchant
def get_merchant_queue(business_id):
    conn = get_db()
    biz = business_exists(conn, business_id)
    if not biz:
        conn.close()
        return jsonify({"error": "Business not found."}), 404
    user = current_user() or {}
    if not _merchant_owns_business(user, biz):
        conn.close()
        return jsonify({"error": "You can only manage your own business."}), 403
    active = conn.execute("""
        SELECT q.*, s.name AS service_name, s.current_estimated_duration
        FROM queue_tickets q JOIN services s ON q.service_id = s.id
        WHERE q.business_id = ? AND q.status = 'in_service'
        ORDER BY q.started_at ASC, q.id ASC LIMIT 1
    """, (business_id,)).fetchone()
    waiting = conn.execute("""
        SELECT q.*, s.name AS service_name, s.current_estimated_duration
        FROM queue_tickets q JOIN services s ON q.service_id = s.id
        WHERE q.business_id = ? AND q.status = 'waiting'
        ORDER BY q.created_at ASC, q.id ASC
    """, (business_id,)).fetchall()
    pending = conn.execute("""
        SELECT q.*, s.name AS service_name, s.current_estimated_duration
        FROM queue_tickets q JOIN services s ON q.service_id = s.id
        WHERE q.business_id = ? AND q.status = 'pending_confirmation'
        ORDER BY q.created_at ASC, q.id ASC
    """, (business_id,)).fetchall()
    completed_today = conn.execute("""
        SELECT COUNT(*) FROM queue_tickets WHERE business_id = ? AND status = 'completed'
        AND {completed_date_filter}
    """.format(completed_date_filter="completed_at::date = CURRENT_DATE" if DATABASE_URL else "date(completed_at) = date('now')"), (business_id,)).fetchone()[0]
    completed_recent = conn.execute("""
        SELECT q.*, s.name AS service_name, s.current_estimated_duration
        FROM queue_tickets q JOIN services s ON q.service_id = s.id
        WHERE q.business_id = ? AND q.status = 'completed'
        ORDER BY q.completed_at DESC, q.id DESC LIMIT 25
    """, (business_id,)).fetchall()
    biz = business_exists(conn, business_id)
    count = refresh_business_count(conn, business_id)
    conn.commit()
    conn.close()
    return jsonify({
        "business": {"id": biz["id"], "name": biz["name"], "status": biz["status"], "current_queue": count},
        "active_patron": ticket_display(active) if active else None,
        "waiting_list": [ticket_display(t) for t in waiting],
        "pending_bookings": [ticket_display(t) for t in pending],
        "completed_list": [ticket_display(t) for t in completed_recent],
        "wait_stats": calculate_dynamic_queue_wait(business_id),
        "completed_today": completed_today,
    }), 200


@app.post("/api/walkin")
@require_merchant
def add_walkin():
    data = request.get_json(silent=True) or {}
    try:
        b_id = int(data.get("business_id", 1))
        s_id = int(data.get("service_id", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "Choose a valid business and service."}), 400
    name = (data.get("customer_name") or "").strip()[:80]
    use_queue_number = bool(data.get("use_queue_number"))
    conn = get_db()
    biz = business_exists(conn, b_id)
    service = conn.execute("SELECT * FROM services WHERE id = ? AND business_id = ?", (s_id, b_id)).fetchone()
    if not biz or not service:
        conn.close()
        return jsonify({"error": "Business or service was not found."}), 404
    user = current_user() or {}
    if not _merchant_owns_business(user, biz):
        conn.close(); return jsonify({"error": "You can only manage your own business."}), 403
    queue_position = conn.execute("SELECT COUNT(*) FROM queue_tickets WHERE business_id = ? AND status IN ('waiting','in_service')", (b_id,)).fetchone()[0] + 1
    display_name = f"#{queue_position}" if use_queue_number or not name else name
    cursor = conn.execute("""
        INSERT INTO queue_tickets (business_id, service_id, customer_name, is_walkin, status, created_at)
        VALUES (?, ?, ?, 1, 'waiting', ?)
    """ + (" RETURNING id" if DATABASE_URL else ""), (b_id, s_id, display_name, now_string()))
    ticket_id = cursor.fetchone()["id"] if DATABASE_URL else cursor.lastrowid
    refresh_business_count(conn, b_id)
    conn.commit()
    conn.close()
    return jsonify({"message": f"{display_name} added to the queue.", "ticket_id": ticket_id, "queue_number": queue_position}), 201


@app.post("/api/appointments")
@require_login
def book_appointment():
    limited = _rate_limit_response("book_appt", f"{_client_ip()}:{ensure_customer_key()}", 20, 600)
    if limited:
        return limited
    data = request.get_json(silent=True) or {}
    try:
        b_id = int(data.get("business_id"))
        s_id = int(data.get("service_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Choose a valid business and service."}), 400
    user = current_user() or {}
    name = (data.get("customer_name") or user.get("name") or "").strip()[:80]
    notes = (data.get("notes") or "").strip()[:500]
    if not name:
        return jsonify({"error": "Please enter the name for this booking."}), 400
    conn = get_db()
    biz = business_exists(conn, b_id)
    service = conn.execute("SELECT * FROM services WHERE id = ? AND business_id = ?", (s_id, b_id)).fetchone()
    if not biz or not service:
        conn.close()
        return jsonify({"error": "This service is not available at that business."}), 404
    if biz["status"] == "closed":
        conn.close()
        return jsonify({"error": "This business is currently closed to new bookings."}), 409
    # The notes triage helper uses a fast local fallback unless optional AI is configured.
    ai_modifier = get_ai_ticket_modifier(service["name"], notes)
    cursor = conn.execute("""
        INSERT INTO queue_tickets (business_id, service_id, customer_name, notes, is_walkin,
            status, ai_duration_modifier, created_at, customer_key)
        VALUES (?, ?, ?, ?, 0, 'pending_confirmation', ?, ?, ?)
    """ + (" RETURNING id" if DATABASE_URL else ""), (b_id, s_id, name, notes, ai_modifier, now_string(), ensure_customer_key()))
    ticket_id = cursor.fetchone()["id"] if DATABASE_URL else cursor.lastrowid
    conn.commit()
    if biz["owner_user_id"]:
        notify_user_devices(
            conn,
            user_id=biz["owner_user_id"],
            title="New CityPulse booking request",
            body=f"{name} requested {service['name']}.",
            data={"type": "booking_request", "ticket_id": ticket_id, "business_id": b_id},
        )
    conn.close()
    return jsonify({
        "message": "Booking request sent. Waiting for the merchant to confirm.",
        "ticket_id": ticket_id,
        "status": "pending_confirmation",
        "business_name": biz["name"],
        "service_name": service["name"],
        "estimated_wait": calculate_dynamic_queue_wait(b_id)["display"],
    }), 201


@app.get("/api/my-bookings")
@require_login
def my_bookings():
    key = ensure_customer_key()
    conn = get_db()
    rows = conn.execute("""
        SELECT q.*, s.name AS service_name, s.current_estimated_duration,
               b.name AS business_name, b.city AS business_city
        FROM queue_tickets q
        JOIN services s ON q.service_id = s.id
        JOIN businesses b ON q.business_id = b.id
        WHERE q.customer_key = ?
        ORDER BY q.created_at DESC, q.id DESC LIMIT 25
    """, (key,)).fetchall()
    results = []
    for row in rows:
        item = ticket_display(row)
        if item["status"] in ("waiting", "in_service"):
            ahead = conn.execute("""
                SELECT COUNT(*) FROM queue_tickets
                WHERE business_id = ? AND status IN ('waiting','in_service')
                  AND (created_at < ? OR (created_at = ? AND id < ?))
            """, (item["business_id"], item["created_at"], item["created_at"], item["id"])).fetchone()[0]
            item["queue_position"] = max(1, ahead + 1)
            item["estimated_wait"] = calculate_dynamic_queue_wait(item["business_id"])["display"]
        else:
            item["queue_position"] = None
            item["estimated_wait"] = calculate_dynamic_queue_wait(item["business_id"])["display"]
        results.append(item)
    conn.close()
    return jsonify(results), 200


@app.put("/api/queue/<int:ticket_id>/decision")
@require_merchant
def decide_booking(ticket_id):
    data = request.get_json(silent=True) or {}
    decision = data.get("decision")
    if decision not in ("accept", "decline"):
        return jsonify({"error": "Decision must be accept or decline."}), 400
    conn = get_db()
    ticket = conn.execute("SELECT * FROM queue_tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not ticket:
        conn.close()
        return jsonify({"error": "Booking request not found."}), 404
    if ticket["status"] != "pending_confirmation":
        conn.close()
        return jsonify({"error": "This booking request has already been handled."}), 409
    new_status = "waiting" if decision == "accept" else "declined"
    response_text = str(data.get("merchant_response") or "").strip()[:500]
    user = current_user() or {}
    biz = business_exists(conn, ticket["business_id"])
    if not _merchant_owns_business(user, biz):
        conn.close(); return jsonify({"error": "You can only respond to bookings for your own business."}), 403
    conn.execute("UPDATE queue_tickets SET status = ?, merchant_response = ? WHERE id = ? AND status = 'pending_confirmation'", (new_status, response_text, ticket_id))
    if decision == "accept":
        refresh_business_count(conn, ticket["business_id"])
    conn.commit()
    if ticket["customer_key"]:
        biz_name = biz["name"] if biz else "CityPulse"
        body = (
            f"{biz_name} confirmed your spot in the queue."
            if decision == "accept"
            else f"{biz_name} could not confirm this request."
        )
        if response_text:
            body = f"{body} {response_text}"
        notify_user_devices(
            conn,
            customer_key=ticket["customer_key"],
            title="Booking accepted" if decision == "accept" else "Booking declined",
            body=body,
            data={"type": "booking_decision", "ticket_id": ticket_id, "status": new_status},
        )
    conn.close()
    return jsonify({
        "message": "Booking accepted. The customer has been notified." if decision == "accept" else "Booking declined. The customer has been notified.",
        "ticket_id": ticket_id,
        "status": new_status,
    }), 200


@app.put("/api/queue/<int:ticket_id>/start")
@require_merchant
def seat_customer(ticket_id):
    conn = get_db()
    ticket = conn.execute("SELECT * FROM queue_tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not ticket:
        conn.close()
        return jsonify({"error": "Ticket not found."}), 404
    user = current_user() or {}
    biz = business_exists(conn, ticket["business_id"])
    if not _merchant_owns_business(user, biz):
        conn.close(); return jsonify({"error": "You can only manage bookings for your own business."}), 403
    now = now_string()
    cursor = conn.execute("UPDATE queue_tickets SET status = 'in_service', started_at = ? WHERE id = ? AND status = 'waiting'", (now, ticket_id))
    if cursor.rowcount == 0:
        conn.close()
        return jsonify({"error": "This customer is not waiting in the queue."}), 409
    refresh_business_count(conn, ticket["business_id"])
    next_waiting = conn.execute("""
        SELECT id, customer_key FROM queue_tickets
        WHERE business_id = ? AND status = 'waiting'
        ORDER BY created_at ASC, id ASC LIMIT 1
    """, (ticket["business_id"],)).fetchone()
    conn.commit()
    biz_name = biz["name"] if biz else "CityPulse"
    if ticket["customer_key"]:
        notify_user_devices(
            conn,
            customer_key=ticket["customer_key"],
            title="It's your turn!",
            body=f"{biz_name} is ready for you now.",
            data={"type": "in_service", "ticket_id": ticket_id},
        )
    if next_waiting and next_waiting["customer_key"] and next_waiting["customer_key"] != ticket["customer_key"]:
        notify_user_devices(
            conn,
            customer_key=next_waiting["customer_key"],
            title="You're up next!",
            body=f"You're #1 in the waiting line at {biz_name}.",
            data={"type": "next_in_queue", "ticket_id": next_waiting["id"]},
        )
    conn.close()
    return jsonify({"message": f"{ticket['customer_name']} is now being served."}), 200


@app.put("/api/queue/<int:ticket_id>/complete")
@require_merchant
def complete_service(ticket_id):
    conn = get_db()
    ticket = conn.execute("SELECT * FROM queue_tickets WHERE id = ?", (ticket_id,)).fetchone()
    if not ticket:
        conn.close()
        return jsonify({"error": "Ticket not found."}), 404
    user = current_user() or {}
    biz = business_exists(conn, ticket["business_id"])
    if not _merchant_owns_business(user, biz):
        conn.close(); return jsonify({"error": "You can only manage bookings for your own business."}), 403
    if ticket["status"] != "in_service":
        conn.close()
        return jsonify({"error": "Only a customer currently in service can be completed."}), 409
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        started = datetime.strptime(ticket["started_at"], "%Y-%m-%d %H:%M:%S") if ticket["started_at"] else None
        duration = max(0, (now - started).total_seconds() / 60.0) if started else 20.0
    except ValueError:
        duration = 20.0
    done_at = now.strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE queue_tickets SET status = 'completed', completed_at = ? WHERE id = ?", (done_at, ticket_id))
    refresh_business_count(conn, ticket["business_id"])
    conn.commit()
    if ticket["customer_key"]:
        biz_name = biz["name"] if biz else "CityPulse"
        notify_user_devices(
            conn,
            customer_key=ticket["customer_key"],
            title="Service completed",
            body=f"Thanks for visiting {biz_name}!",
            data={"type": "completed", "ticket_id": ticket_id},
        )
    conn.close()
    new_ema = update_service_ema(ticket["service_id"], duration)
    return jsonify({"message": "Service completed.", "duration": round(duration, 1), "new_ema": new_ema}), 200


@app.put("/api/businesses/<int:business_id>/status")
@require_merchant
def set_business_status(business_id):
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    if status not in ("open", "busy", "closed"):
        return jsonify({"error": "Choose open, busy, or closed."}), 400
    conn = get_db()
    user = current_user() or {}
    biz = business_exists(conn, business_id)
    if not biz:
        conn.close(); return jsonify({"error": "Business not found."}), 404
    if not _merchant_owns_business(user, biz):
        conn.close(); return jsonify({"error": "You can only update your own business."}), 403
    cursor = conn.execute("UPDATE businesses SET status = ? WHERE id = ?", (status, business_id))
    conn.commit()
    conn.close()
    if cursor.rowcount == 0:
        return jsonify({"error": "Business not found."}), 404
    return jsonify({"message": f"Business status updated to {status}.", "status": status}), 200


@app.errorhandler(404)
def handle_404(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Endpoint not found."}), 404
    return err


@app.errorhandler(405)
def handle_405(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Method not allowed."}), 405
    return err


@app.errorhandler(500)
def handle_500(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Internal server error."}), 500
    return err


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true", port=int(os.getenv("PORT", "5000")))
