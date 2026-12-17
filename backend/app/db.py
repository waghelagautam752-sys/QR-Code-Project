"""Database abstraction supporting PostgreSQL (production) and SQLite (local/test)."""

from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
import threading
from typing import Any, Iterator, Optional


class DatabaseError(Exception):
    """Base database error."""


class DuplicateRecordError(DatabaseError):
    """Raised when a unique constraint is violated."""


class IntegrityConstraintError(DatabaseError):
    """Raised when a foreign key or check constraint fails."""


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS colleges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
    college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
    qr_token TEXT UNIQUE,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (
        (role = 'student' AND college_id IS NOT NULL AND qr_token IS NOT NULL)
        OR (role IN ('volunteer', 'admin'))
    )
);

CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'General',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS volunteer_game_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    assigned_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (volunteer_id, game_id)
);

CREATE TABLE IF NOT EXISTS participations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    result TEXT NOT NULL CHECK (result IN ('winner', 'participant')),
    points INTEGER NOT NULL CHECK (points IN (5, 10)),
    is_valid INTEGER NOT NULL DEFAULT 1,
    idempotency_key TEXT NOT NULL UNIQUE,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (student_id, game_id),
    CHECK (
        (result = 'winner' AND points = 10) OR
        (result = 'participant' AND points = 5)
    )
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
CREATE INDEX IF NOT EXISTS idx_users_college_id ON users(college_id);
CREATE INDEX IF NOT EXISTS idx_users_qr_token ON users(qr_token);
CREATE INDEX IF NOT EXISTS idx_volunteer_assignments_volunteer ON volunteer_game_assignments(volunteer_id);
CREATE INDEX IF NOT EXISTS idx_participations_student ON participations(student_id);
CREATE INDEX IF NOT EXISTS idx_participations_game ON participations(game_id);
CREATE INDEX IF NOT EXISTS idx_participations_valid ON participations(is_valid);
CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC);
"""


@dataclass
class DBConnection:
    """Thin unified wrapper around a DB connection."""

    raw_conn: Any
    backend: str  # "sqlite" or "postgres"

    def _adapt_sql(self, sql: str) -> str:
        if self.backend == "postgres":
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        adapted = self._adapt_sql(sql)
        try:
            cur = self.raw_conn.cursor()
            cur.execute(adapted, params)
            return cur
        except Exception as exc:
            msg = str(exc).lower()
            if "unique" in msg or "duplicate" in msg:
                raise DuplicateRecordError(str(exc)) from exc
            if "foreign key" in msg or "check constraint" in msg or "violates" in msg:
                raise IntegrityConstraintError(str(exc)) from exc
            raise DatabaseError(str(exc)) from exc

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return row
        if hasattr(row, "keys"):
            return {k: row[k] for k in row.keys()}
        cols = [desc[0] for desc in cur.description]
        return dict(zip(cols, row))

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        if not rows:
            return []
        if isinstance(rows[0], dict):
            return list(rows)
        if hasattr(rows[0], "keys"):
            return [{k: r[k] for k in r.keys()} for r in rows]
        cols = [desc[0] for desc in cur.description]
        return [dict(zip(cols, r)) for r in rows]

    def insert_and_get_id(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        if self.backend == "postgres":
            adapted = self._adapt_sql(sql)
            if "returning" not in adapted.lower():
                adapted = f"{adapted} RETURNING id"
            row = self.fetchone(adapted, params)
            return int(row["id"])  # type: ignore[index]
        cur = self.execute(sql, params)
        return int(cur.lastrowid)


class Database:
    """Thread-safe database manager for PostgreSQL and SQLite."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.is_postgres = database_url.startswith("postgresql://") or database_url.startswith("postgres://")
        self._lock = threading.RLock()
        self._sqlite_path = self._parse_sqlite_path(database_url) if not self.is_postgres else ""
        self._pg_pool: Any = None
        if self.is_postgres:
            try:
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool

                self._pg_pool = ConnectionPool(
                    conninfo=self.database_url,
                    min_size=1,
                    max_size=10,
                    max_idle=90,
                    max_lifetime=240,
                    kwargs={"row_factory": dict_row, "autocommit": True},
                    open=True,
                )
            except ImportError:
                self._pg_pool = None

    @staticmethod
    def _parse_sqlite_path(url: str) -> str:
        if url == "sqlite:///:memory:":
            return ":memory:"
        if url.startswith("sqlite:///"):
            return url[len("sqlite:///"):]
        return url

    def _connect_raw(self) -> Any:
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(self.database_url, row_factory=dict_row, autocommit=False)

        conn = sqlite3.connect(
            self._sqlite_path,
            check_same_thread=False,
            timeout=30.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        if self._sqlite_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    @contextmanager
    def connection(self) -> Iterator[DBConnection]:
        if self.is_postgres:
            if self._pg_pool is not None:
                with self._pg_pool.connection() as raw:
                    try:
                        yield DBConnection(raw, "postgres")
                    except DatabaseError as exc:
                        if "closed" in str(exc).lower() or "ssl" in str(exc).lower():
                            raw.close()
                            fresh = self._connect_raw()
                            try:
                                yield DBConnection(fresh, "postgres")
                            finally:
                                fresh.close()
                        else:
                            raise
            else:
                raw = self._connect_raw()
                try:
                    yield DBConnection(raw, "postgres")
                finally:
                    raw.close()
        else:
            with self._lock:
                raw = self._connect_raw()
                try:
                    yield DBConnection(raw, "sqlite")
                finally:
                    raw.close()

    @contextmanager
    def transaction(self) -> Iterator[DBConnection]:
        if self.is_postgres:
            if self._pg_pool is not None:
                with self._pg_pool.connection() as raw:
                    db_conn = DBConnection(raw, "postgres")
                    try:
                        raw.execute("BEGIN")
                        yield db_conn
                        raw.execute("COMMIT")
                    except Exception:
                        try:
                            raw.execute("ROLLBACK")
                        except Exception:
                            pass
                        raise
            else:
                raw = self._connect_raw()
                db_conn = DBConnection(raw, "postgres")
                try:
                    yield db_conn
                    raw.commit()
                except Exception:
                    raw.rollback()
                    raise
                finally:
                    raw.close()
        else:
            with self._lock:
                raw = self._connect_raw()
                db_conn = DBConnection(raw, "sqlite")
                try:
                    raw.execute("BEGIN IMMEDIATE;")
                    yield db_conn
                    raw.execute("COMMIT;")
                except Exception:
                    try:
                        raw.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    raw.close()

    def init_schema(self, postgres_schema_sql: Optional[str] = None) -> None:
        if self.is_postgres:
            if postgres_schema_sql is None:
                raise ValueError("postgres_schema_sql is required for PostgreSQL initialization")
            with self.transaction() as conn:
                conn.raw_conn.execute(postgres_schema_sql)
        else:
            self.apply_sqlite_script(SQLITE_SCHEMA)

    def apply_sqlite_script(self, sql: str) -> None:
        with self._lock:
            raw = self._connect_raw()
            try:
                raw.executescript(sql)
            finally:
                raw.close()
