import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Iterator

from config import DB_PATH, DEFAULT_DISCLOSURE, DEFAULT_IST_SLOTS


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _ensure_column(con: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with get_db() as con:
        con.executescript(
            """
            -- Existing legacy Creator Studio tables preserved
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT DEFAULT 'General',
                source_url TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                verification_status TEXT DEFAULT 'unverified',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS content (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER,
                title TEXT NOT NULL,
                platform TEXT DEFAULT 'Instagram',
                content_type TEXT DEFAULT 'Post',
                body TEXT DEFAULT '',
                status TEXT DEFAULT 'draft',
                created_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(id)
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_id INTEGER NOT NULL,
                decision TEXT NOT NULL,
                reviewer_note TEXT DEFAULT '',
                decided_at TEXT NOT NULL,
                FOREIGN KEY(content_id) REFERENCES content(id)
            );
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_id INTEGER NOT NULL,
                publish_at TEXT NOT NULL,
                channel TEXT NOT NULL,
                status TEXT DEFAULT 'planned',
                FOREIGN KEY(content_id) REFERENCES content(id)
            );
            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                details TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            -- Automation Center Tables
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'creator',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login_at TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS affiliate_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                marketplace TEXT NOT NULL DEFAULT 'www.amazon.in',
                tracking_tag TEXT DEFAULT '',
                affiliate_url TEXT NOT NULL,
                short_code TEXT NOT NULL UNIQUE,
                disclosure_text TEXT NOT NULL,
                disclosure_verified INTEGER NOT NULL DEFAULT 0,
                is_approved INTEGER NOT NULL DEFAULT 0,
                click_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS generated_content (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                affiliate_link_id INTEGER,
                platform TEXT NOT NULL DEFAULT 'both',
                content_type TEXT NOT NULL DEFAULT 'post',
                title TEXT NOT NULL,
                caption TEXT NOT NULL,
                short_description TEXT DEFAULT '',
                hashtags TEXT DEFAULT '',
                cta TEXT DEFAULT '',
                creative_concept TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                disclosure_text TEXT NOT NULL,
                ai_provider TEXT DEFAULT 'local-template',
                ai_model TEXT DEFAULT 'template-v1',
                validation_status TEXT NOT NULL DEFAULT 'pending',
                validation_errors TEXT DEFAULT '[]',
                approval_status TEXT NOT NULL DEFAULT 'draft',
                created_by INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE,
                FOREIGN KEY(affiliate_link_id) REFERENCES affiliate_links(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                generated_content_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                slot_date TEXT NOT NULL,
                slot_time_ist TEXT NOT NULL,
                scheduled_at_utc TEXT NOT NULL,
                scheduled_at_ist TEXT NOT NULL,
                ig_status TEXT NOT NULL DEFAULT 'pending',
                fb_status TEXT NOT NULL DEFAULT 'pending',
                ig_media_id TEXT DEFAULT '',
                fb_post_id TEXT DEFAULT '',
                ig_error TEXT DEFAULT '',
                fb_error TEXT DEFAULT '',
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 3,
                last_attempt_at TEXT DEFAULT '',
                next_retry_at TEXT DEFAULT '',
                locked_by TEXT DEFAULT '',
                locked_at TEXT DEFAULT '',
                overall_status TEXT NOT NULL DEFAULT 'scheduled',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(generated_content_id) REFERENCES generated_content(id) ON DELETE CASCADE,
                FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_slot_per_day
                ON scheduled_posts(slot_date, slot_time_ist)
                WHERE overall_status != 'cancelled';

            CREATE TABLE IF NOT EXISTS social_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                platform TEXT NOT NULL,
                account_id TEXT NOT NULL,
                account_name TEXT NOT NULL,
                username TEXT DEFAULT '',
                page_id TEXT DEFAULT '',
                token_encrypted TEXT NOT NULL DEFAULT '',
                token_expires_at TEXT DEFAULT '',
                scopes TEXT DEFAULT '',
                connection_status TEXT NOT NULL DEFAULT 'disconnected',
                test_mode_only INTEGER NOT NULL DEFAULT 1,
                last_verified_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(platform, account_id)
            );

            CREATE TABLE IF NOT EXISTS publishing_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scheduled_post_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                attempt_number INTEGER NOT NULL DEFAULT 1,
                mode TEXT NOT NULL DEFAULT 'test',
                action TEXT NOT NULL DEFAULT 'publish',
                status TEXT NOT NULL,
                external_post_id TEXT DEFAULT '',
                http_status INTEGER DEFAULT 0,
                error_code TEXT DEFAULT '',
                error_message TEXT DEFAULT '',
                response_excerpt TEXT DEFAULT '',
                executed_at TEXT NOT NULL,
                FOREIGN KEY(scheduled_post_id) REFERENCES scheduled_posts(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS analytics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                metric_date TEXT NOT NULL,
                product_id INTEGER,
                platform TEXT NOT NULL DEFAULT 'all',
                posts_scheduled INTEGER NOT NULL DEFAULT 0,
                posts_published INTEGER NOT NULL DEFAULT 0,
                posts_failed INTEGER NOT NULL DEFAULT 0,
                affiliate_clicks INTEGER NOT NULL DEFAULT 0,
                last_synced_at TEXT NOT NULL,
                UNIQUE(metric_date, product_id, platform)
            );

            CREATE TABLE IF NOT EXISTS automation_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                is_enabled INTEGER NOT NULL DEFAULT 0,
                test_mode INTEGER NOT NULL DEFAULT 1,
                daily_target INTEGER NOT NULL DEFAULT 5,
                timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
                slot_times_json TEXT NOT NULL,
                auto_generate_content INTEGER NOT NULL DEFAULT 1,
                auto_schedule_approved INTEGER NOT NULL DEFAULT 1,
                default_marketplace TEXT NOT NULL DEFAULT 'www.amazon.in',
                required_disclosure TEXT NOT NULL,
                min_retry_backoff_sec INTEGER NOT NULL DEFAULT 60,
                max_retries INTEGER NOT NULL DEFAULT 3,
                updated_by INTEGER,
                updated_at TEXT NOT NULL
            );
            """
        )

        # Safe column migrations for existing `products` table
        _ensure_column(con, "products", "description", "TEXT DEFAULT ''")
        _ensure_column(con, "products", "price", "REAL")
        _ensure_column(con, "products", "currency", "TEXT DEFAULT 'INR'")
        _ensure_column(con, "products", "image_url", "TEXT DEFAULT ''")
        _ensure_column(con, "products", "image_permission_status", "TEXT DEFAULT 'unverified'")
        _ensure_column(con, "products", "availability_status", "TEXT DEFAULT 'unknown'")
        _ensure_column(con, "products", "approval_status", "TEXT DEFAULT 'pending'")
        _ensure_column(con, "products", "source_type", "TEXT DEFAULT 'manual'")
        _ensure_column(con, "products", "external_asin", "TEXT DEFAULT ''")
        _ensure_column(con, "products", "affiliate_url", "TEXT DEFAULT ''")
        _ensure_column(con, "products", "validation_errors", "TEXT DEFAULT '[]'")
        _ensure_column(con, "products", "created_by", "INTEGER")
        _ensure_column(con, "products", "updated_at", "TEXT DEFAULT ''")

        # Seed automation_settings singleton row if missing
        existing = con.execute("SELECT id FROM automation_settings WHERE id = 1").fetchone()
        if not existing:
            con.execute(
                """
                INSERT INTO automation_settings (
                    id, is_enabled, test_mode, daily_target, timezone, slot_times_json,
                    auto_generate_content, auto_schedule_approved, default_marketplace,
                    required_disclosure, min_retry_backoff_sec, max_retries, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    0,
                    1,
                    5,
                    "Asia/Kolkata",
                    json.dumps(DEFAULT_IST_SLOTS),
                    1,
                    1,
                    "www.amazon.in",
                    DEFAULT_DISCLOSURE,
                    60,
                    3,
                    now_iso(),
                ),
            )


def log_activity(action: str, details: str = "") -> None:
    with get_db() as con:
        con.execute(
            "INSERT INTO activity_logs(action, details, created_at) VALUES(?,?,?)",
            (action, details, now_iso()),
        )
