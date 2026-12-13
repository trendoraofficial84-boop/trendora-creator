from collections import defaultdict, deque
from functools import wraps
import os
import secrets
import threading
import time
from flask import g, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_db, now_iso

_rate_lock = threading.Lock()
_rate_buckets: dict[str, deque] = defaultdict(deque)


def ensure_csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def verify_csrf_token() -> bool:
    expected = session.get("csrf_token", "")
    provided = request.headers.get("X-CSRF-Token", "") or (
        request.form.get("csrf_token", "") if request.form else ""
    )
    return bool(expected and provided and secrets.compare_digest(expected, provided))


def check_rate_limit(bucket: str, limit: int = 30, window_seconds: int = 60) -> bool:
    ip = request.remote_addr or "local"
    key = f"{bucket}:{ip}"
    now = time.monotonic()
    with _rate_lock:
        q = _rate_buckets[key]
        while q and now - q[0] > window_seconds:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def rate_limit(bucket: str, limit: int = 30, window_seconds: int = 60):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not check_rate_limit(bucket, limit=limit, window_seconds=window_seconds):
                return jsonify(error="Rate limit exceeded. Please wait a moment and try again."), 429
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def ensure_env_creator_account() -> dict | None:
    """Seed or sync the dedicated creator login from environment variables (never hardcoded)."""
    password = os.environ.get("TRENDORA_ADMIN_PASSWORD", "").strip()
    if len(password) < 8:
        return None
    username = os.environ.get("TRENDORA_ADMIN_USERNAME", "trendora_creator").strip() or "trendora_creator"
    email = os.environ.get("TRENDORA_ADMIN_EMAIL", "creator@trendora.local").strip().lower() or "creator@trendora.local"
    ts = now_iso()
    with get_db() as con:
        existing = con.execute(
            "SELECT * FROM users WHERE lower(username)=lower(?)",
            (username,),
        ).fetchone()
        if existing:
            if not check_password_hash(existing["password_hash"], password):
                con.execute(
                    "UPDATE users SET password_hash=?, email=?, is_active=1 WHERE id=?",
                    (generate_password_hash(password), email, existing["id"]),
                )
            row = con.execute(
                "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE id=?",
                (existing["id"],),
            ).fetchone()
            return dict(row)
        cur = con.execute(
            """
            INSERT INTO users (username, email, password_hash, role, is_active, created_at, last_login_at)
            VALUES (?, ?, ?, 'admin', 1, ?, '')
            """,
            (username, email, generate_password_hash(password), ts),
        )
        row = con.execute(
            "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row)


def load_current_user():
    uid = session.get("user_id")
    if not uid:
        g.current_user = None
        return None
    with get_db() as con:
        row = con.execute(
            "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE id = ?",
            (uid,),
        ).fetchone()
    if not row:
        # Recover signed session on ephemeral serverless instances
        auth_user = session.get("auth_username")
        env_user = ensure_env_creator_account()
        if env_user and auth_user and env_user["username"].lower() == str(auth_user).lower():
            session["user_id"] = env_user["id"]
            g.current_user = env_user
            return env_user
        profile = session.get("user_profile")
        if profile and profile.get("username") and profile.get("email"):
            with get_db() as con:
                existing = con.execute(
                    "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE lower(username)=lower(?)",
                    (profile["username"],),
                ).fetchone()
                if existing:
                    session["user_id"] = existing["id"]
                    g.current_user = dict(existing)
                    return g.current_user
                cur = con.execute(
                    """
                    INSERT INTO users (username, email, password_hash, role, is_active, created_at, last_login_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        profile["username"],
                        profile["email"],
                        profile.get("pw_hash", "!session-rehydrated"),
                        profile.get("role", "creator"),
                        now_iso(),
                        now_iso(),
                    ),
                )
                rehydrated = con.execute(
                    "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE id=?",
                    (cur.lastrowid,),
                ).fetchone()
                session["user_id"] = rehydrated["id"]
                g.current_user = dict(rehydrated)
                return g.current_user
        session.pop("user_id", None)
        session.pop("auth_username", None)
        session.pop("user_profile", None)
        g.current_user = None
        return None
    if not row["is_active"]:
        session.pop("user_id", None)
        session.pop("auth_username", None)
        g.current_user = None
        return None
    g.current_user = dict(row)
    return g.current_user


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = getattr(g, "current_user", None) or load_current_user()
        if not user:
            return jsonify(error="Authentication required. Please sign in."), 401
        return fn(*args, **kwargs)

    return wrapper


def csrf_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not verify_csrf_token():
                return jsonify(error="Invalid or missing CSRF token. Refresh the page and retry."), 403
        return fn(*args, **kwargs)

    return wrapper


def create_user(username: str, email: str, password: str, role: str = "creator") -> dict:
    username = username.strip()
    email = email.strip().lower()
    if len(username) < 3:
        raise ValueError("Username must be at least 3 characters.")
    if "@" not in email or "." not in email:
        raise ValueError("Valid email address is required.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    pw_hash = generate_password_hash(password)
    ts = now_iso()
    with get_db() as con:
        existing = con.execute(
            "SELECT id FROM users WHERE lower(username)=lower(?) OR lower(email)=?",
            (username, email),
        ).fetchone()
        if existing:
            raise ValueError("Username or email is already registered.")
        cur = con.execute(
            """
            INSERT INTO users (username, email, password_hash, role, is_active, created_at, last_login_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (username, email, pw_hash, role, ts, ts),
        )
        uid = cur.lastrowid
        row = con.execute(
            "SELECT id, username, email, role, is_active, created_at, last_login_at FROM users WHERE id=?",
            (uid,),
        ).fetchone()
    return dict(row)


def authenticate_user(identifier: str, password: str) -> dict | None:
    ident = identifier.strip().lower()
    if not ident or not password:
        return None
    ensure_env_creator_account()
    with get_db() as con:
        row = con.execute(
            "SELECT * FROM users WHERE lower(username)=? OR lower(email)=?",
            (ident, ident),
        ).fetchone()
        if not row or not row["is_active"]:
            return None
        if not check_password_hash(row["password_hash"], password):
            return None
        con.execute("UPDATE users SET last_login_at=? WHERE id=?", (now_iso(), row["id"]))
        user = dict(row)
        user.pop("password_hash", None)
        return user
