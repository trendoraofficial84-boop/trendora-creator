from contextlib import contextmanager
from datetime import datetime
import json
import re
import sqlite3
from typing import Any, Iterator

import config
from config import DEFAULT_DISCLOSURE, DEFAULT_IST_SLOTS

# Keep module-level attribute for backward compatibility (including test overrides)
DB_PATH = config.DB_PATH


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def use_postgres() -> bool:
    return bool(config.DATABASE_URL)


def _translate_qmarks_to_percent_s(sql: str) -> str:
    """Replace SQLite '?' placeholders with psycopg '%s' outside string literals."""
    out: list[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _translate_ddl_for_postgres(sql: str) -> str:
    sql = re.sub(
        r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "SERIAL PRIMARY KEY",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql, flags=re.IGNORECASE)
    return sql


class DualRow:
    """Row wrapper matching sqlite3.Row semantics (dict(row), list(row), row[0], row['col'])."""

    def __init__(self, mapping: dict[str, Any]):
        self._keys = list(mapping.keys())
        self._values = [mapping[k] for k in self._keys]
        self._map = mapping

    def keys(self) -> list[str]:
        return self._keys

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __contains__(self, key: object) -> bool:
        return key in self._map

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


class _PgCursorWrapper:
    def __init__(self, rows: list[DualRow] | None = None, lastrowid: int | None = None):
        self._rows = rows or []
        self._idx = 0
        self.lastrowid = lastrowid

    def fetchone(self) -> DualRow | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[DualRow]:
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest


class _PgConnectionWrapper:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params: tuple | list = ()) -> _PgCursorWrapper:
        stripped = sql.strip()
        upper = stripped.upper()
        if upper.startswith("PRAGMA "):
            return _PgCursorWrapper()
        if upper == "BEGIN IMMEDIATE":
            self._conn.execute("BEGIN")
            return _PgCursorWrapper()

        pg_sql = _translate_qmarks_to_percent_s(stripped)
        is_insert = upper.startswith("INSERT INTO ")
        add_returning = is_insert and "RETURNING " not in upper and "ON CONFLICT" not in upper
        if add_returning:
            pg_sql = pg_sql.rstrip(";") + " RETURNING id"

        cur = self._conn.execute(pg_sql, tuple(params) if params else None)
        if add_returning:
            fetched = cur.fetchone()
            lid = fetched["id"] if fetched else None
            return _PgCursorWrapper(lastrowid=lid)

        if cur.description is not None:
            raw_rows = cur.fetchall()
            return _PgCursorWrapper(rows=[DualRow(dict(r)) for r in raw_rows])
        return _PgCursorWrapper()

    def executescript(self, script: str) -> None:
        pg_script = _translate_ddl_for_postgres(script)
        # Split statements safely on semicolons outside single-quoted literals
        stmts: list[str] = []
        buf: list[str] = []
        in_single = False
        i = 0
        while i < len(pg_script):
            ch = pg_script[i]
            if ch == "'":
                buf.append(ch)
                if in_single and i + 1 < len(pg_script) and pg_script[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = not in_single
            elif ch == ";" and not in_single:
                stmt = "".join(buf).strip()
                if stmt:
                    stmts.append(stmt)
                buf = []
            else:
                buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            stmts.append(tail)

        for stmt in stmts:
            # Remove leading comment lines so pure-comment blocks are skipped
            cleaned = "\n".join(
                line for line in stmt.splitlines() if not line.strip().startswith("--")
            ).strip()
            if cleaned:
                self._conn.execute(cleaned)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def get_db() -> Iterator[Any]:
    if use_postgres():
        import psycopg
        from psycopg.rows import dict_row

        raw_conn = psycopg.connect(config.DATABASE_URL, row_factory=dict_row, connect_timeout=15)
        conn = _PgConnectionWrapper(raw_conn)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    db_file = DB_PATH if DB_PATH != config.DB_PATH else config.DB_PATH
    conn = sqlite3.connect(db_file, timeout=30.0, check_same_thread=False)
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
def transaction() -> Iterator[Any]:
    with get_db() as conn:
        if not use_postgres():
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def _ensure_column(con: Any, table: str, column: str, definition: str) -> None:
    if use_postgres():
        rows = con.execute(
            """
            SELECT column_name AS name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
            """,
            (table,),
        ).fetchall()
        cols = {row["name"] for row in rows}
        pg_def = _translate_ddl_for_postgres(definition)
        if column not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {pg_def}")
        return

    cols = {row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with get_db() as con:
        con.executescript(
            """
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
