"""Database abstraction supporting Neon.tech PostgreSQL and SQLite WAL."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Iterator, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    import psycopg
    from psycopg import errors as pg_errors
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - optional when running SQLite-only
    psycopg = None  # type: ignore[assignment]
    pg_errors = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]

try:
    from psycopg_pool import ConnectionPool, PoolTimeout
except ImportError:  # pragma: no cover - optional fallback if pool package missing
    ConnectionPool = None  # type: ignore[assignment,misc]
    PoolTimeout = None  # type: ignore[assignment,misc]

logger = logging.getLogger("envision.db")

try:
    from .engine.timing import record_phase_ms as _record_phase_ms
except ImportError:  # pragma: no cover
    def _record_phase_ms(phase: str, elapsed_ms: float, *, count_delta: int = 1) -> None:
        return None

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})
_BASELINE_MIGRATION_VERSION = "0001_initial_schema"
_BASELINE_MIGRATION_NAME = "Initial Brick 1 Envision schema"
_SAVEPOINT_SEQ = itertools.count(1)


def _is_vercel_runtime() -> bool:
    raw = os.getenv("VERCEL", "").strip().lower()
    return raw in {"1", "true", "yes", "on"} or bool(os.getenv("VERCEL_ENV", "").strip())


class DatabaseError(Exception):
    """Base database error."""


class DatabasePoolTimeoutError(DatabaseError):
    """Raised when acquiring a connection from the PostgreSQL pool times out."""


class IntegrityConstraintError(DatabaseError):
    """Raised when an integrity constraint (unique, foreign key, check, trigger) fails."""


class DuplicateRecordError(IntegrityConstraintError):
    """Raised when a unique or primary-key constraint is violated."""


class ForeignKeyViolationError(IntegrityConstraintError):
    """Raised when a foreign key constraint is violated."""


SQLITE_TABLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS colleges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL UNIQUE,
    cc_code TEXT,
    is_custom INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    phone TEXT,
    role TEXT NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
    college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
    custom_college_name TEXT,
    custom_cc_name TEXT,
    qr_secret TEXT,
    static_qr_code TEXT,
    totp_secret TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    CONSTRAINT chk_student_college CHECK (
        (
            role = 'student'
            AND (
                college_id IS NOT NULL
                OR (custom_college_name IS NOT NULL AND TRIM(custom_college_name) <> '')
            )
        )
        OR (role IN ('volunteer', 'admin'))
    )
);

CREATE TABLE IF NOT EXISTS cc_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    college_name TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL DEFAULT 'General',
    description TEXT NOT NULL DEFAULT '',
    winner_points INTEGER NOT NULL DEFAULT 10 CHECK (winner_points >= 0),
    participant_points INTEGER NOT NULL DEFAULT 5 CHECK (participant_points >= 0),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS volunteer_game_assignments (
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    assigned_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (volunteer_id, game_id)
);

CREATE TABLE IF NOT EXISTS participations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    result TEXT NOT NULL CHECK (result IN ('winner', 'participant')),
    points INTEGER NOT NULL CHECK (points >= 0),
    is_valid INTEGER NOT NULL DEFAULT 1,
    voided_at TEXT,
    voided_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    notes TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- uq_participations_active_student_game created in SQLITE_INDEXES_AND_TRIGGERS_SCHEMA
-- (student_id, game_id)
-- WHERE is_valid = 1;

CREATE TABLE IF NOT EXISTS score_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    participation_id INTEGER NOT NULL REFERENCES participations(id) ON DELETE RESTRICT,
    actor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    action_type TEXT NOT NULL CHECK (
        action_type IN ('VERIFY', 'CORRECT_SCORE', 'REVERSE', 'RESTORE')
    ),
    prev_result TEXT,
    new_result TEXT,
    prev_points INTEGER,
    new_points INTEGER,
    prev_valid INTEGER,
    new_valid INTEGER,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS qr_scan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    student_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    token_status TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    scanned_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS otp_challenges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('telegram', 'email', 'dev')),
    purpose TEXT NOT NULL CHECK (purpose IN ('register', 'login', 'reset')),
    otp_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    refresh_token_hash TEXT NOT NULL UNIQUE,
    ip_hash TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    rotated_to_session_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pow_used_challenges (
    challenge_id TEXT PRIMARY KEY,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    actor_key TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (actor_key, endpoint, key)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL DEFAULT '',
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_role TEXT NOT NULL DEFAULT 'anonymous',
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    outcome TEXT NOT NULL DEFAULT 'success',
    reason_code TEXT NOT NULL DEFAULT '',
    ip_hash TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL DEFAULT '{}',
    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS reset_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL CHECK (scope IN ('scores_only', 'users_only', 'full_reset')),
    backup_filename TEXT NOT NULL,
    backup_sha256 TEXT NOT NULL,
    executed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

"""

SQLITE_INDEXES_AND_TRIGGERS_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_participations_active_student_game
    ON participations(student_id, game_id)
    WHERE is_valid = 1;

CREATE INDEX IF NOT EXISTS idx_colleges_cc_code ON colleges(cc_code);
CREATE INDEX IF NOT EXISTS idx_colleges_name_lower_btrim ON colleges(LOWER(TRIM(name)));
CREATE INDEX IF NOT EXISTS idx_cc_codes_active ON cc_codes(is_active);
CREATE INDEX IF NOT EXISTS idx_cc_codes_created_by ON cc_codes(created_by);
CREATE INDEX IF NOT EXISTS idx_cc_codes_code_upper ON cc_codes(UPPER(code));
CREATE INDEX IF NOT EXISTS idx_users_role_active ON users(role, is_active);
CREATE INDEX IF NOT EXISTS idx_users_college_id ON users(college_id);
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users(LOWER(email));
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_static_qr_code
    ON users(static_qr_code)
    WHERE static_qr_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_volunteer_assignments_game ON volunteer_game_assignments(game_id);

CREATE INDEX IF NOT EXISTS idx_participations_game_id ON participations(game_id);
CREATE INDEX IF NOT EXISTS idx_participations_valid_game_created
    ON participations(is_valid, game_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_valid_student_points
    ON participations(is_valid, student_id, points);
CREATE INDEX IF NOT EXISTS idx_participations_volunteer_created
    ON participations(volunteer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_created_at
    ON participations(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_idempotency
    ON participations(idempotency_key);
CREATE INDEX IF NOT EXISTS idx_participations_voided_by
    ON participations(voided_by);
CREATE INDEX IF NOT EXISTS idx_participations_student_valid_created
    ON participations(student_id, is_valid, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_score_adjustments_participation
    ON score_adjustments(participation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_score_adjustments_actor_id
    ON score_adjustments(actor_id);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_volunteer_scanned
    ON qr_scan_events(volunteer_id, scanned_at DESC);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_student
    ON qr_scan_events(student_id, scanned_at DESC);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_game_id
    ON qr_scan_events(game_id);

CREATE INDEX IF NOT EXISTS idx_otp_challenges_target_purpose
    ON otp_challenges(target, purpose, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_otp_challenges_expires_at
    ON otp_challenges(expires_at);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_pow_used_challenges_expires_at
    ON pow_used_challenges(expires_at);
CREATE INDEX IF NOT EXISTS idx_idempotency_keys_expires_at ON idempotency_keys(expires_at);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor_created ON audit_logs(actor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action_created ON audit_logs(action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_system_state_updated_by ON system_state(updated_by);
CREATE INDEX IF NOT EXISTS idx_reset_snapshots_executed_by ON reset_snapshots(executed_by);

CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Table audit_logs is immutable: UPDATE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'Table audit_logs is immutable: DELETE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS trg_score_adjustments_no_update
BEFORE UPDATE ON score_adjustments
BEGIN
    SELECT RAISE(ABORT, 'Table score_adjustments is immutable: UPDATE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS trg_score_adjustments_no_delete
BEFORE DELETE ON score_adjustments
BEGIN
    SELECT RAISE(ABORT, 'Table score_adjustments is immutable: DELETE is not permitted');
END;
"""


SQLITE_SCHEMA = f"{SQLITE_TABLES_SCHEMA}\n{SQLITE_INDEXES_AND_TRIGGERS_SCHEMA}"

_SQLITE_LEGACY_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "colleges": (
        ("cc_code", "TEXT"),
        ("is_custom", "INTEGER NOT NULL DEFAULT 0"),
        ("approved", "INTEGER NOT NULL DEFAULT 1"),
    ),
    "users": (
        ("phone", "TEXT"),
        ("custom_college_name", "TEXT"),
        ("custom_cc_name", "TEXT"),
        ("qr_secret", "TEXT"),
        # SQLite forbids UNIQUE on ALTER TABLE ADD COLUMN; uniqueness is enforced
        # by idx_users_static_qr_code (partial unique index WHERE static_qr_code IS NOT NULL).
        ("static_qr_code", "TEXT"),
        ("totp_secret", "TEXT"),
        ("totp_last_used_step", "INTEGER"),
        # SQLite forbids non-constant DEFAULT (datetime('now')) on ALTER TABLE ADD COLUMN.
        ("updated_at", "TEXT"),
    ),
    "games": (
        ("winner_points", "INTEGER NOT NULL DEFAULT 10 CHECK (winner_points >= 0)"),
        ("participant_points", "INTEGER NOT NULL DEFAULT 5 CHECK (participant_points >= 0)"),
    ),
    "participations": (
        ("voided_at", "TEXT"),
        ("voided_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ),
    "sessions": (
        ("rotated_to_session_id", "TEXT"),
    ),
    "audit_logs": (
        ("request_id", "TEXT NOT NULL DEFAULT ''"),
        ("actor_role", "TEXT NOT NULL DEFAULT 'anonymous'"),
        ("outcome", "TEXT NOT NULL DEFAULT 'success'"),
        ("reason_code", "TEXT NOT NULL DEFAULT ''"),
        ("ip_hash", "TEXT NOT NULL DEFAULT ''"),
        ("details_json", "TEXT NOT NULL DEFAULT '{}'"),
    ),
}

_POSTGRES_LEGACY_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "colleges": (
        ("cc_code", "VARCHAR(64)"),
        ("is_custom", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("approved", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ),
    "users": (
        ("phone", "TEXT"),
        ("custom_college_name", "VARCHAR(255)"),
        ("custom_cc_name", "VARCHAR(255)"),
        ("qr_secret", "VARCHAR(128)"),
        ("static_qr_code", "VARCHAR(128)"),
        ("totp_secret", "VARCHAR(128)"),
        ("totp_last_used_step", "INTEGER"),
        ("updated_at", "TIMESTAMPTZ NOT NULL DEFAULT NOW()"),
    ),
    "games": (
        ("winner_points", "INTEGER NOT NULL DEFAULT 10 CHECK (winner_points >= 0)"),
        ("participant_points", "INTEGER NOT NULL DEFAULT 5 CHECK (participant_points >= 0)"),
    ),
    "participations": (
        ("voided_at", "TIMESTAMPTZ"),
        ("voided_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ),
    "sessions": (
        ("rotated_to_session_id", "VARCHAR(64)"),
    ),
    "audit_logs": (
        ("request_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("actor_role", "VARCHAR(32) NOT NULL DEFAULT 'anonymous'"),
        ("outcome", "VARCHAR(32) NOT NULL DEFAULT 'success'"),
        ("reason_code", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("ip_hash", "VARCHAR(128) NOT NULL DEFAULT ''"),
        ("details_json", "JSONB NOT NULL DEFAULT '{}'::jsonb"),
    ),
}


def _sqlite_table_exists(raw: sqlite3.Connection, table: str) -> bool:
    row = raw.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _sqlite_table_columns(raw: sqlite3.Connection, table: str) -> set[str]:
    rows = raw.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _check_clauses_reference(table_sql: str, token: str) -> bool:
    sql_lower = table_sql.lower()
    needle = token.lower()
    for match in re.finditer(r"\bcheck\s*\(", sql_lower):
        depth = 1
        idx = match.end()
        while idx < len(sql_lower) and depth > 0:
            ch = sql_lower[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        clause = sql_lower[match.end() : max(match.end(), idx - 1)]
        if needle in clause:
            return True
    return False


def _sqlite_users_needs_rebuild(raw: sqlite3.Connection, user_cols: set[str]) -> bool:
    if "qr_secret" not in user_cols or "static_qr_code" not in user_cols:
        return True
    row = raw.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
    ).fetchone()
    if row is None or not row[0]:
        return False
    return _check_clauses_reference(str(row[0]), "qr_token")


def _sqlite_participations_has_unconditional_unique(raw: sqlite3.Connection) -> bool:
    row = raw.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'participations'"
    ).fetchone()
    if row is None or not row[0]:
        return False
    compact_sql = re.sub(r"\s+", "", str(row[0]).lower())
    if "unique(student_id,game_id)" in compact_sql:
        return True

    idx_rows = raw.execute("PRAGMA index_list(participations)").fetchall()
    for idx in idx_rows:
        idx_name = str(idx[1])
        is_unique = int(idx[2]) == 1
        origin = str(idx[3]) if len(idx) > 3 else ""
        is_partial = int(idx[4]) == 1 if len(idx) > 4 else False
        if not is_unique or is_partial or origin == "pk":
            continue
        escaped_name = idx_name.replace('"', '""')
        col_rows = raw.execute(f'PRAGMA index_info("{escaped_name}")').fetchall()
        cols = [str(c[2]) for c in sorted(col_rows, key=lambda c: int(c[0]))]
        if cols == ["student_id", "game_id"]:
            return True
    return False


def _rebuild_legacy_sqlite_users(raw: sqlite3.Connection) -> None:
    """Rebuild legacy SQLite `users` to drop old qr_token CHECK constraint and add new columns."""
    existing_cols = _sqlite_table_columns(raw, "users")
    phone_expr = "phone" if "phone" in existing_cols else "NULL"
    custom_college_expr = (
        "custom_college_name" if "custom_college_name" in existing_cols else "NULL"
    )
    custom_cc_expr = "custom_cc_name" if "custom_cc_name" in existing_cols else "NULL"
    qr_secret_expr = (
        "COALESCE(NULLIF(TRIM(qr_secret), ''), lower(hex(randomblob(32))))"
        if "qr_secret" in existing_cols
        else "lower(hex(randomblob(32)))"
    )
    if "static_qr_code" in existing_cols and "qr_token" in existing_cols:
        static_qr_expr = "COALESCE(NULLIF(TRIM(static_qr_code), ''), NULLIF(TRIM(qr_token), ''))"
    elif "static_qr_code" in existing_cols:
        static_qr_expr = "NULLIF(TRIM(static_qr_code), '')"
    elif "qr_token" in existing_cols:
        static_qr_expr = "NULLIF(TRIM(qr_token), '')"
    else:
        static_qr_expr = "NULL"
    totp_expr = "totp_secret" if "totp_secret" in existing_cols else "NULL"
    totp_step_expr = "totp_last_used_step" if "totp_last_used_step" in existing_cols else "NULL"
    is_active_expr = "COALESCE(is_active, 1)" if "is_active" in existing_cols else "1"
    created_expr = (
        "COALESCE(NULLIF(TRIM(created_at), ''), datetime('now'))"
        if "created_at" in existing_cols
        else "datetime('now')"
    )
    if "updated_at" in existing_cols and "created_at" in existing_cols:
        updated_expr = "COALESCE(NULLIF(TRIM(updated_at), ''), NULLIF(TRIM(created_at), ''), datetime('now'))"
    elif "updated_at" in existing_cols:
        updated_expr = "COALESCE(NULLIF(TRIM(updated_at), ''), datetime('now'))"
    else:
        updated_expr = created_expr

    fk_row = raw.execute("PRAGMA foreign_keys;").fetchone()
    fk_was_on = bool(fk_row and int(fk_row[0]) == 1)
    if fk_was_on:
        raw.execute("PRAGMA foreign_keys = OFF;")
    try:
        raw.execute("BEGIN IMMEDIATE;")
        try:
            raw.execute("DROP TABLE IF EXISTS users_new;")
            raw.execute(
                """
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    phone TEXT,
                    role TEXT NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
                    college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
                    custom_college_name TEXT,
                    custom_cc_name TEXT,
                    qr_secret TEXT,
                    static_qr_code TEXT,
                    totp_secret TEXT,
                    totp_last_used_step INTEGER,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    CONSTRAINT chk_student_college CHECK (
                        (
                            role = 'student'
                            AND (
                                college_id IS NOT NULL
                                OR (custom_college_name IS NOT NULL AND TRIM(custom_college_name) <> '')
                            )
                        )
                        OR (role IN ('volunteer', 'admin'))
                    )
                )
                """
            )
            raw.execute(
                f"""
                INSERT INTO users_new (
                    id, email, password_hash, full_name, phone, role, college_id,
                    custom_college_name, custom_cc_name, qr_secret, static_qr_code,
                    totp_secret, totp_last_used_step, is_active, created_at, updated_at
                )
                SELECT
                    id, email, password_hash, full_name, {phone_expr}, role, college_id,
                    {custom_college_expr}, {custom_cc_expr}, {qr_secret_expr}, {static_qr_expr},
                    {totp_expr}, {totp_step_expr}, {is_active_expr}, {created_expr}, {updated_expr}
                FROM users
                """
            )
            raw.execute("DROP TABLE users;")
            raw.execute("ALTER TABLE users_new RENAME TO users;")
            raw.execute("COMMIT;")
        except Exception:
            if raw.in_transaction:
                raw.execute("ROLLBACK;")
            raise
    finally:
        if fk_was_on:
            raw.execute("PRAGMA foreign_keys = ON;")
            fk_violations = raw.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise DatabaseError(f"Foreign key violations after rebuilding users: {fk_violations}")


def _rebuild_legacy_sqlite_participations(raw: sqlite3.Connection) -> None:
    """Rebuild legacy SQLite `participations` to add void columns and drop unconditional UNIQUE(student_id, game_id)."""
    existing_cols = _sqlite_table_columns(raw, "participations")
    voided_at_expr = "voided_at" if "voided_at" in existing_cols else "NULL"
    voided_by_expr = "voided_by" if "voided_by" in existing_cols else "NULL"
    notes_expr = "COALESCE(notes, '')" if "notes" in existing_cols else "''"
    idem_expr = "idempotency_key" if "idempotency_key" in existing_cols else "NULL"
    created_expr = (
        "COALESCE(created_at, datetime('now'))"
        if "created_at" in existing_cols
        else "datetime('now')"
    )
    if "updated_at" in existing_cols and "created_at" in existing_cols:
        updated_expr = "COALESCE(updated_at, created_at, datetime('now'))"
    elif "updated_at" in existing_cols:
        updated_expr = "COALESCE(updated_at, datetime('now'))"
    else:
        updated_expr = created_expr
    is_valid_expr = "COALESCE(is_valid, 1)" if "is_valid" in existing_cols else "1"

    fk_row = raw.execute("PRAGMA foreign_keys;").fetchone()
    fk_was_on = bool(fk_row and int(fk_row[0]) == 1)
    if fk_was_on:
        raw.execute("PRAGMA foreign_keys = OFF;")
    try:
        raw.execute("BEGIN IMMEDIATE;")
        try:
            raw.execute("DROP TABLE IF EXISTS participations_new;")
            raw.execute(
                """
                CREATE TABLE participations_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
                    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    result TEXT NOT NULL CHECK (result IN ('winner', 'participant')),
                    points INTEGER NOT NULL CHECK (points >= 0),
                    is_valid INTEGER NOT NULL DEFAULT 1,
                    voided_at TEXT,
                    voided_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            raw.execute(
                f"""
                INSERT INTO participations_new (
                    id, student_id, game_id, volunteer_id, result, points,
                    is_valid, voided_at, voided_by, notes, idempotency_key,
                    created_at, updated_at
                )
                SELECT
                    id, student_id, game_id, volunteer_id, result, points,
                    {is_valid_expr}, {voided_at_expr}, {voided_by_expr},
                    {notes_expr}, {idem_expr}, {created_expr}, {updated_expr}
                FROM participations
                """
            )
            raw.execute("DROP TABLE participations;")
            raw.execute("ALTER TABLE participations_new RENAME TO participations;")
            raw.execute("COMMIT;")
        except Exception:
            if raw.in_transaction:
                raw.execute("ROLLBACK;")
            raise
    finally:
        if fk_was_on:
            raw.execute("PRAGMA foreign_keys = ON;")
            fk_violations = raw.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise DatabaseError(
                    f"Foreign key violations after rebuilding participations: {fk_violations}"
                )


def _log_event(level: int, event: str, **fields: Any) -> None:
    """Emit structured JSON log message without leaking credentials."""
    payload = {"event": event, **fields}
    logger.log(level, json.dumps(payload, default=str))


def _adapt_sql_placeholders(sql: str, backend: str) -> str:
    """Translate SQLite `?` placeholders to PostgreSQL `%s` outside string literals."""
    if backend != "postgres" or "?" not in sql:
        return sql

    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if not in_single and not in_double:
            if ch == "-" and i + 1 < n and sql[i + 1] == "-":
                end = sql.find("\n", i)
                if end == -1:
                    out.append(sql[i:])
                    break
                out.append(sql[i : end + 1])
                i = end + 1
                continue
            if ch == "/" and i + 1 < n and sql[i + 1] == "*":
                end = sql.find("*/", i + 2)
                if end == -1:
                    out.append(sql[i:])
                    break
                out.append(sql[i : end + 2])
                i = end + 2
                continue
            if ch == "$":
                tag_match = re.match(r"\$[A-Za-z_0-9]*\$", sql[i:])
                if tag_match:
                    tag = tag_match.group(0)
                    end = sql.find(tag, i + len(tag))
                    if end == -1:
                        out.append(sql[i:])
                        break
                    out.append(sql[i : end + len(tag)])
                    i = end + len(tag)
                    continue
        if ch == "'" and not in_double:
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "?" and not in_single and not in_double:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def select_for_update(
    sql: str,
    backend: str = "postgres",
    *,
    of: Optional[str] = None,
) -> str:
    """Append `FOR UPDATE` (or `FOR UPDATE OF <table>`) on PostgreSQL; unchanged on SQLite."""
    cleaned = sql.rstrip()
    has_semicolon = cleaned.endswith(";")
    if has_semicolon:
        cleaned = cleaned[:-1].rstrip()

    if backend == "postgres" and not re.search(
        r"\bfor\s+update(?:\s+of\s+[a-zA-Z0-9_.,\s]+)?$",
        cleaned,
        re.IGNORECASE,
    ):
        clean_of = (of or "").strip()
        if clean_of:
            cleaned = f"{cleaned} FOR UPDATE OF {clean_of}"
        else:
            cleaned = f"{cleaned} FOR UPDATE"

    return f"{cleaned};" if has_semicolon else cleaned


def _normalize_postgres_url(url: str) -> str:
    """Normalize PostgreSQL URL for Neon.tech (`sslmode=require` on non-local hosts)."""
    parsed = urlsplit(url)
    scheme = "postgresql" if parsed.scheme == "postgres" else parsed.scheme
    host = (parsed.hostname or "").lower()
    query_items = dict(parse_qsl(parsed.query, keep_blank_values=True))

    if host not in _LOCAL_HOSTS and "sslmode" not in query_items:
        query_items["sslmode"] = "require"

    return urlunsplit((scheme, parsed.netloc, parsed.path, urlencode(query_items), parsed.fragment))


def _map_db_exception(exc: Exception, backend: str) -> DatabaseError:
    """Map driver-specific exceptions to typed DatabaseError subclasses."""
    if isinstance(exc, DatabaseError):
        return exc
    if backend == "postgres" and PoolTimeout is not None and isinstance(exc, PoolTimeout):
        return DatabasePoolTimeoutError(str(exc))
    if backend == "postgres" and pg_errors is not None:
        if isinstance(exc, pg_errors.UniqueViolation):
            return DuplicateRecordError(str(exc))
        if isinstance(exc, pg_errors.ForeignKeyViolation):
            return ForeignKeyViolationError(str(exc))
        if isinstance(
            exc,
            (
                pg_errors.CheckViolation,
                pg_errors.NotNullViolation,
                pg_errors.ExclusionViolation,
                pg_errors.IntegrityError,
            ),
        ):
            return IntegrityConstraintError(str(exc))
        if isinstance(exc, getattr(psycopg, "Error", Exception)):
            return DatabaseError(str(exc))

    if backend == "sqlite" and isinstance(exc, sqlite3.IntegrityError):
        err_name = getattr(exc, "sqlite_errorname", "") or ""
        msg = str(exc).lower()
        if err_name in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY") or "unique constraint" in msg:
            return DuplicateRecordError(str(exc))
        if err_name == "SQLITE_CONSTRAINT_FOREIGNKEY" or "foreign key constraint" in msg:
            return ForeignKeyViolationError(str(exc))
        return IntegrityConstraintError(str(exc))

    if isinstance(exc, sqlite3.Error):
        return DatabaseError(str(exc))

    return DatabaseError(str(exc))


@dataclass
class DBConnection:
    """Thin unified wrapper around a PostgreSQL or SQLite connection."""

    raw_conn: Any
    backend: str  # "sqlite" or "postgres"

    def _adapt_sql(self, sql: str) -> str:
        return _adapt_sql_placeholders(sql, self.backend)

    def select_for_update(self, sql: str, *, of: Optional[str] = None) -> str:
        """Return SQL with `FOR UPDATE` (or `FOR UPDATE OF <table>`) on PostgreSQL."""
        return select_for_update(sql, self.backend, of=of)

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Create a nested SQL SAVEPOINT so inner errors roll back without aborting the outer tx."""
        if self.backend == "postgres":
            try:
                with self.raw_conn.transaction():
                    yield
            except DatabaseError:
                raise
            except Exception as exc:
                if psycopg is not None and isinstance(exc, getattr(psycopg, "Error", ())):
                    raise _map_db_exception(exc, "postgres") from exc
                raise
            return

        sp_name = f"sp_{next(_SAVEPOINT_SEQ)}"
        try:
            self.raw_conn.execute(f"SAVEPOINT {sp_name};")
        except sqlite3.Error as exc:
            raise _map_db_exception(exc, "sqlite") from exc
        try:
            yield
        except Exception as exc:
            try:
                self.raw_conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
                self.raw_conn.execute(f"RELEASE SAVEPOINT {sp_name};")
            except sqlite3.Error:
                pass
            if isinstance(exc, sqlite3.Error) and not isinstance(exc, DatabaseError):
                raise _map_db_exception(exc, "sqlite") from exc
            raise
        else:
            try:
                self.raw_conn.execute(f"RELEASE SAVEPOINT {sp_name};")
            except sqlite3.Error as exc:
                raise _map_db_exception(exc, "sqlite") from exc

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        adapted = self._adapt_sql(sql)
        t0 = time.perf_counter()
        try:
            cur = self.raw_conn.cursor()
            cur.execute(adapted, params)
            return cur
        except Exception as exc:
            raise _map_db_exception(exc, self.backend) from exc
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            _record_phase_ms("db", elapsed_ms)
            if elapsed_ms >= 50.0:
                _log_event(
                    logging.WARNING,
                    "db_slow_query",
                    backend=self.backend,
                    duration_ms=round(elapsed_ms, 2),
                    sql_hash=hashlib.sha256(adapted.encode("utf-8", "ignore")).hexdigest()[:12],
                )

    def executemany(self, sql: str, seq_of_params: Sequence[tuple[Any, ...]]) -> Any:
        adapted = self._adapt_sql(sql)
        t0 = time.perf_counter()
        try:
            cur = self.raw_conn.cursor()
            cur.executemany(adapted, seq_of_params)
            return cur
        except Exception as exc:
            raise _map_db_exception(exc, self.backend) from exc
        finally:
            _record_phase_ms("db", (time.perf_counter() - t0) * 1000.0)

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

    def fetchone_for_update(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
        *,
        of: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Execute a single-row SELECT using `FOR UPDATE` (optionally `OF <table>`) on PostgreSQL."""
        return self.fetchone(self.select_for_update(sql, of=of), params)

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
            adapted = self._adapt_sql(sql).rstrip().rstrip(";")
            if not re.search(r"\bRETURNING\b\s+\S+(?:\s*,\s*\S+)*\s*$", adapted, re.IGNORECASE):
                adapted = f"{adapted} RETURNING id"
            row = self.fetchone(adapted, params)
            if row is None:
                raise DatabaseError("INSERT ... RETURNING id produced no row")
            return int(row["id"])
        cur = self.execute(sql, params)
        return int(cur.lastrowid)


class Database:
    """Thread-safe database manager for Neon.tech PostgreSQL and SQLite WAL."""

    def __init__(
        self,
        database_url: str,
        min_size: Optional[int] = None,
        max_size: Optional[int] = None,
        statement_timeout_ms: Optional[int] = None,
    ) -> None:
        self.database_url = database_url
        self.is_postgres = database_url.startswith("postgresql://") or database_url.startswith("postgres://")
        self.backend = "postgres" if self.is_postgres else "sqlite"
        self._lock = threading.RLock()
        self._sqlite_path = "" if self.is_postgres else self._parse_sqlite_path(database_url)
        self._sqlite_conn: Optional[sqlite3.Connection] = None
        self._sqlite_wal_active = False
        self._sqlite_read_local = threading.local()
        self._sqlite_read_conns: list[sqlite3.Connection] = []
        self._sqlite_tx_local = threading.local()
        self._savepoint_seq = 0
        self._pg_url = _normalize_postgres_url(database_url) if self.is_postgres else ""
        self._pg_pool: Any = None
        self._pg_tx_local = threading.local()
        self._pg_conn_last_used: dict[int, float] = {}
        self._pg_idle_check_seconds = 20.0

        is_vercel = _is_vercel_runtime()
        default_min = 0 if is_vercel else 1
        default_max = 2 if is_vercel else 5
        if min_size is not None:
            resolved_min = max(0, int(min_size))
        else:
            raw_min = os.getenv("DB_POOL_MIN_SIZE", "").strip()
            try:
                resolved_min = max(0, int(raw_min)) if raw_min else default_min
            except ValueError:
                resolved_min = default_min
        if max_size is not None:
            resolved_max = max(1, int(max_size))
        else:
            raw_max = os.getenv("DB_POOL_MAX_SIZE", "").strip()
            try:
                resolved_max = max(1, int(raw_max)) if raw_max else default_max
            except ValueError:
                resolved_max = default_max
        if resolved_max < resolved_min:
            resolved_max = max(1, resolved_min)
        self._pool_min_size = resolved_min
        self._pool_max_size = resolved_max

        if statement_timeout_ms is not None:
            parsed_timeout = int(statement_timeout_ms)
            self._statement_timeout_ms: Optional[int] = parsed_timeout if parsed_timeout > 0 else None
        else:
            raw_timeout = os.getenv("DB_STATEMENT_TIMEOUT_MS", "").strip()
            if raw_timeout:
                try:
                    parsed_timeout = int(raw_timeout)
                    self._statement_timeout_ms = parsed_timeout if parsed_timeout > 0 else None
                except ValueError:
                    self._statement_timeout_ms = None
            else:
                self._statement_timeout_ms = None

        if self.is_postgres:
            if psycopg is None:
                raise DatabaseError("psycopg is required for PostgreSQL connections")
            if ConnectionPool is not None:
                pool_kwargs: dict[str, Any] = {
                    "row_factory": dict_row,
                    "autocommit": True,
                    "prepare_threshold": None,
                }
                check_fn = getattr(ConnectionPool, "check_connection", None)

                def _idle_gated_check(conn: Any) -> None:
                    now = time.monotonic()
                    cid = id(conn)
                    last_used = self._pg_conn_last_used.get(cid, 0.0)
                    if last_used and (now - last_used) < self._pg_idle_check_seconds:
                        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
                            raise RuntimeError("pooled connection is closed or broken")
                        return
                    if check_fn is not None:
                        check_fn(conn)
                    self._pg_conn_last_used[cid] = now

                pool_args: dict[str, Any] = {
                    "conninfo": self._pg_url,
                    "min_size": resolved_min,
                    "max_size": resolved_max,
                    "timeout": 5.0,
                    "max_idle": 30 if is_vercel else 90,
                    "max_lifetime": 180 if is_vercel else 240,
                    "kwargs": pool_kwargs,
                    "open": True,
                }
                if check_fn is not None:
                    pool_args["check"] = _idle_gated_check
                self._pg_pool = ConnectionPool(**pool_args)
            else:
                _log_event(
                    logging.WARNING,
                    "db_pool_unavailable",
                    backend="postgres",
                    detail="psycopg_pool not installed; falling back to direct connections",
                )

    @staticmethod
    def _parse_sqlite_path(url: str) -> str:
        if url == "sqlite:///:memory:":
            return ":memory:"
        if url.startswith("sqlite:///"):
            return url[len("sqlite:///") :]
        return url

    def _connect_pg_raw(self) -> Any:
        if psycopg is None:
            raise DatabaseError("psycopg is required for PostgreSQL connections")
        return psycopg.connect(
            self._pg_url,
            row_factory=dict_row,
            autocommit=True,
            prepare_threshold=None,
        )

    def _get_sqlite_conn(self) -> sqlite3.Connection:
        if self._sqlite_conn is None:
            conn = sqlite3.connect(
                self._sqlite_path,
                check_same_thread=False,
                timeout=5.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            if self._sqlite_path != ":memory:":
                mode_row = conn.execute("PRAGMA journal_mode = WAL;").fetchone()
                mode = str(mode_row[0]).lower() if mode_row and mode_row[0] is not None else ""
                self._sqlite_wal_active = mode == "wal"
            else:
                self._sqlite_wal_active = False
            self._sqlite_conn = conn
        return self._sqlite_conn

    def _get_sqlite_read_conn(self) -> sqlite3.Connection:
        conn = getattr(self._sqlite_read_local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(
            self._sqlite_path,
            check_same_thread=False,
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA query_only = ON;")
        self._sqlite_read_local.conn = conn
        with self._lock:
            self._sqlite_read_conns.append(conn)
        return conn

    def select_for_update(self, sql: str, *, of: Optional[str] = None) -> str:
        """Return SQL with `FOR UPDATE` (or `FOR UPDATE OF <table>`) on PostgreSQL."""
        return select_for_update(sql, self.backend, of=of)

    @contextmanager
    def connection(self) -> Iterator[DBConnection]:
        """Yield a single pooled/serialized DB connection in autocommit read mode."""
        if self.is_postgres:
            if self._pg_pool is not None:
                with self._pg_pool.connection(timeout=5.0) as raw:
                    if getattr(raw, "closed", False):
                        raise DatabaseError("Acquired closed PostgreSQL connection from pool")
                    try:
                        yield DBConnection(raw, "postgres")
                    finally:
                        if not getattr(raw, "closed", False) and not getattr(raw, "broken", False):
                            self._pg_conn_last_used[id(raw)] = time.monotonic()
            else:
                raw = self._connect_pg_raw()
                try:
                    yield DBConnection(raw, "postgres")
                finally:
                    raw.close()
        else:
            if self._sqlite_path != ":memory:":
                if self._sqlite_conn is None:
                    with self._lock:
                        self._get_sqlite_conn()
                if self._sqlite_wal_active and getattr(self._sqlite_tx_local, "depth", 0) == 0:
                    read_conn = self._get_sqlite_read_conn()
                    yield DBConnection(read_conn, "sqlite")
                    return
            with self._lock:
                raw = self._get_sqlite_conn()
                yield DBConnection(raw, "sqlite")

    @contextmanager
    def transaction(self) -> Iterator[DBConnection]:
        """Yield a transactional DB connection (`BEGIN IMMEDIATE` on SQLite, ACID tx on Postgres)."""
        timeout_ms = getattr(self, "_statement_timeout_ms", None)
        if self.is_postgres:
            if self._pg_pool is not None:
                with self._pg_pool.connection(timeout=5.0) as raw:
                    db_conn = DBConnection(raw, "postgres")
                    try:
                        with raw.transaction():
                            if timeout_ms is not None and timeout_ms > 0:
                                raw.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
                            yield db_conn
                    except DatabaseError:
                        raise
                    except Exception as exc:
                        if psycopg is not None and isinstance(exc, getattr(psycopg, "Error", ())):
                            raise _map_db_exception(exc, "postgres") from exc
                        raise
                    finally:
                        if not getattr(raw, "closed", False) and not getattr(raw, "broken", False):
                            self._pg_conn_last_used[id(raw)] = time.monotonic()
            else:
                raw = self._connect_pg_raw()
                db_conn = DBConnection(raw, "postgres")
                try:
                    with raw.transaction():
                        if timeout_ms is not None and timeout_ms > 0:
                            raw.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
                        yield db_conn
                except DatabaseError:
                    raise
                except Exception as exc:
                    if psycopg is not None and isinstance(exc, getattr(psycopg, "Error", ())):
                        raise _map_db_exception(exc, "postgres") from exc
                    raise
                finally:
                    raw.close()
        else:
            with self._lock:
                raw = self._get_sqlite_conn()
                db_conn = DBConnection(raw, "sqlite")
                nested = raw.in_transaction
                sp_name = ""
                if nested:
                    seq = next(_SAVEPOINT_SEQ)
                    self._savepoint_seq = seq
                    sp_name = f"sp_{seq}"
                    raw.execute(f"SAVEPOINT {sp_name};")
                else:
                    raw.execute("BEGIN IMMEDIATE;")
                prev_depth = getattr(self._sqlite_tx_local, "depth", 0)
                self._sqlite_tx_local.depth = prev_depth + 1
                try:
                    yield db_conn
                    if nested:
                        raw.execute(f"RELEASE SAVEPOINT {sp_name};")
                    elif raw.in_transaction:
                        raw.execute("COMMIT;")
                except Exception as exc:
                    try:
                        if nested:
                            raw.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
                            raw.execute(f"RELEASE SAVEPOINT {sp_name};")
                        elif raw.in_transaction:
                            raw.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    if isinstance(exc, sqlite3.Error) and not isinstance(exc, DatabaseError):
                        raise _map_db_exception(exc, "sqlite") from exc
                    raise
                finally:
                    self._sqlite_tx_local.depth = prev_depth

    def _resolve_postgres_schema(self, postgres_schema_sql: Optional[str]) -> str:
        if postgres_schema_sql is not None:
            return postgres_schema_sql
        default_path = Path(__file__).resolve().parents[2] / "database" / "schema.sql"
        if default_path.exists():
            return default_path.read_text(encoding="utf-8")
        raise ValueError("postgres_schema_sql is required when database/schema.sql is not present")

    def _upgrade_legacy_columns(self, conn: DBConnection) -> None:
        """Idempotently add missing columns, rebuild legacy tables, and backfill before indexes/triggers."""
        if conn.backend == "postgres":
            self._upgrade_legacy_postgres(conn)
        else:
            self._upgrade_legacy_sqlite(conn.raw_conn)

    def _upgrade_legacy_sqlite(self, raw: sqlite3.Connection) -> None:
        needs_users_rebuild = False
        if _sqlite_table_exists(raw, "users"):
            needs_users_rebuild = _sqlite_users_needs_rebuild(
                raw, _sqlite_table_columns(raw, "users")
            )

        needs_participations_rebuild = False
        if _sqlite_table_exists(raw, "participations"):
            part_cols = _sqlite_table_columns(raw, "participations")
            needs_participations_rebuild = (
                "voided_at" not in part_cols
                or "voided_by" not in part_cols
                or _sqlite_participations_has_unconditional_unique(raw)
            )

        raw.execute("BEGIN IMMEDIATE;")
        try:
            for table, columns in _SQLITE_LEGACY_COLUMNS.items():
                if not _sqlite_table_exists(raw, table):
                    continue
                if table == "users" and needs_users_rebuild:
                    continue
                if table == "participations" and needs_participations_rebuild:
                    continue
                existing_cols = _sqlite_table_columns(raw, table)
                for col_name, col_def in columns:
                    if col_name not in existing_cols:
                        raw.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def};")

            if not needs_users_rebuild and _sqlite_table_exists(raw, "users"):
                user_cols = _sqlite_table_columns(raw, "users")
                if "qr_token" in user_cols and "static_qr_code" in user_cols:
                    raw.execute(
                        """
                        UPDATE users
                        SET static_qr_code = TRIM(qr_token)
                        WHERE qr_token IS NOT NULL
                          AND TRIM(qr_token) <> ''
                          AND (static_qr_code IS NULL OR TRIM(static_qr_code) = '')
                          AND TRIM(qr_token) NOT IN (
                              SELECT static_qr_code
                              FROM users
                              WHERE static_qr_code IS NOT NULL
                          )
                        """
                    )
                if "qr_secret" in user_cols:
                    empty_secret_rows = raw.execute(
                        "SELECT id FROM users WHERE qr_secret IS NULL OR TRIM(qr_secret) = ''"
                    ).fetchall()
                    for row in empty_secret_rows:
                        raw.execute(
                            "UPDATE users SET qr_secret = ? WHERE id = ?",
                            (secrets.token_hex(32), int(row[0])),
                        )
                if "updated_at" in user_cols:
                    if "created_at" in user_cols:
                        raw.execute(
                            """
                            UPDATE users
                            SET updated_at = COALESCE(NULLIF(TRIM(created_at), ''), datetime('now'))
                            WHERE updated_at IS NULL OR TRIM(updated_at) = ''
                            """
                        )
                    else:
                        raw.execute(
                            """
                            UPDATE users
                            SET updated_at = datetime('now')
                            WHERE updated_at IS NULL OR TRIM(updated_at) = ''
                            """
                        )

            if _sqlite_table_exists(raw, "audit_logs"):
                audit_cols = _sqlite_table_columns(raw, "audit_logs")
                if "details" in audit_cols and "details_json" in audit_cols:
                    pending = raw.execute(
                        """
                        SELECT 1
                        FROM audit_logs
                        WHERE details IS NOT NULL
                          AND TRIM(CAST(details AS TEXT)) <> ''
                          AND TRIM(CAST(details AS TEXT)) <> '{}'
                          AND (details_json IS NULL OR TRIM(details_json) = '' OR details_json = '{}')
                        LIMIT 1
                        """
                    ).fetchone()
                    if pending is not None:
                        raw.execute("DROP TRIGGER IF EXISTS trg_audit_logs_no_update;")
                        raw.execute(
                            """
                            UPDATE audit_logs
                            SET details_json = CAST(details AS TEXT)
                            WHERE details IS NOT NULL
                              AND TRIM(CAST(details AS TEXT)) <> ''
                              AND TRIM(CAST(details AS TEXT)) <> '{}'
                              AND (details_json IS NULL OR TRIM(details_json) = '' OR details_json = '{}')
                            """
                        )

            raw.execute("COMMIT;")
        except Exception:
            if raw.in_transaction:
                raw.execute("ROLLBACK;")
            raise

        if needs_users_rebuild:
            _rebuild_legacy_sqlite_users(raw)
        if needs_participations_rebuild:
            _rebuild_legacy_sqlite_participations(raw)

    def _upgrade_legacy_postgres(self, conn: DBConnection) -> None:
        def _table_exists(table: str) -> bool:
            row = conn.fetchone("SELECT to_regclass(?) AS reg", (f"public.{table}",))
            return row is not None and row.get("reg") is not None

        def _table_columns(table: str) -> dict[str, str]:
            rows = conn.fetchall(
                """
                SELECT column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = ?
                """,
                (table,),
            )
            return {str(r["column_name"]): str(r.get("data_type", "")).lower() for r in rows}

        for table, columns in _POSTGRES_LEGACY_COLUMNS.items():
            if not _table_exists(table):
                continue
            existing_cols = _table_columns(table)
            for col_name, col_def in columns:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col_name} {col_def};")

        if _table_exists("participations"):
            legacy_constraints = conn.fetchall(
                """
                SELECT conname
                FROM pg_constraint
                WHERE conrelid = 'participations'::regclass
                  AND conname IN ('uq_student_game', 'chk_result_points')
                """
            )
            for row in legacy_constraints:
                conname = str(row.get("conname") or "").strip()
                if conname:
                    conn.execute(f"ALTER TABLE participations DROP CONSTRAINT IF EXISTS {conname};")

        if _table_exists("users"):
            chk_row = conn.fetchone(
                """
                SELECT pg_get_constraintdef(oid) AS def
                FROM pg_constraint
                WHERE conname = 'chk_student_college'
                  AND conrelid = 'users'::regclass
                """
            )
            if chk_row is not None and "qr_token" in str(chk_row.get("def", "")).lower():
                conn.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS chk_student_college;")
                conn.execute(
                    """
                    ALTER TABLE users ADD CONSTRAINT chk_student_college CHECK (
                        (
                            role = 'student'
                            AND (
                                college_id IS NOT NULL
                                OR (custom_college_name IS NOT NULL AND BTRIM(custom_college_name) <> '')
                            )
                        )
                        OR (role IN ('volunteer', 'admin'))
                    )
                    """
                )

            user_cols = _table_columns("users")
            if "qr_token" in user_cols and "static_qr_code" in user_cols:
                conn.execute(
                    """
                    UPDATE users
                    SET static_qr_code = BTRIM(qr_token)
                    WHERE qr_token IS NOT NULL
                      AND BTRIM(qr_token) <> ''
                      AND (static_qr_code IS NULL OR BTRIM(static_qr_code) = '')
                      AND BTRIM(qr_token) NOT IN (
                          SELECT static_qr_code
                          FROM users
                          WHERE static_qr_code IS NOT NULL
                      )
                    """
                )
            if "qr_secret" in user_cols:
                empty_secret_rows = conn.fetchall(
                    "SELECT id FROM users WHERE qr_secret IS NULL OR BTRIM(qr_secret) = ''"
                )
                for row in empty_secret_rows:
                    conn.execute(
                        "UPDATE users SET qr_secret = ? WHERE id = ?",
                        (secrets.token_hex(32), int(row["id"])),
                    )

        if _table_exists("audit_logs"):
            audit_cols = _table_columns("audit_logs")
            if audit_cols.get("details") == "jsonb" and "details_json" in audit_cols:
                pending = conn.fetchone(
                    """
                    SELECT 1 AS has_rows
                    FROM audit_logs
                    WHERE details IS NOT NULL
                      AND details <> '{}'::jsonb
                      AND (details_json IS NULL OR details_json = '{}'::jsonb)
                    LIMIT 1
                    """
                )
                if pending is not None:
                    conn.execute("DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs;")
                    conn.execute(
                        """
                        UPDATE audit_logs
                        SET details_json = details
                        WHERE details IS NOT NULL
                          AND details <> '{}'::jsonb
                          AND (details_json IS NULL OR details_json = '{}'::jsonb)
                        """
                    )

    def init_schema(self, postgres_schema_sql: Optional[str] = None) -> None:
        """Explicitly initialize the base schema idempotently (never called at import time)."""
        if self.is_postgres:
            schema_sql = self._resolve_postgres_schema(postgres_schema_sql)
            checksum = hashlib.sha256(schema_sql.encode("utf-8")).hexdigest()
            with self.transaction() as conn:
                try:
                    self._upgrade_legacy_columns(conn)
                    conn.raw_conn.execute(schema_sql)
                except Exception as exc:
                    raise _map_db_exception(exc, "postgres") from exc
                conn.execute(
                    """
                    INSERT INTO schema_migrations (version, name, checksum)
                    VALUES (?, ?, ?)
                    ON CONFLICT (version) DO NOTHING
                    """,
                    (_BASELINE_MIGRATION_VERSION, _BASELINE_MIGRATION_NAME, checksum),
                )
        else:
            checksum = hashlib.sha256(SQLITE_SCHEMA.encode("utf-8")).hexdigest()
            with self._lock:
                raw = self._get_sqlite_conn()
                try:
                    raw.executescript(SQLITE_TABLES_SCHEMA)
                    self._upgrade_legacy_columns(DBConnection(raw, "sqlite"))
                    raw.executescript(SQLITE_INDEXES_AND_TRIGGERS_SCHEMA)
                    raw.execute(
                        """
                        INSERT INTO schema_migrations (version, name, checksum)
                        VALUES (?, ?, ?)
                        ON CONFLICT (version) DO NOTHING
                        """,
                        (_BASELINE_MIGRATION_VERSION, _BASELINE_MIGRATION_NAME, checksum),
                    )
                except sqlite3.Error as exc:
                    raise _map_db_exception(exc, "sqlite") from exc

    def migrate(
        self,
        migrations: Optional[Sequence[tuple[str, str, str]]] = None,
        postgres_schema_sql: Optional[str] = None,
    ) -> list[str]:
        """Idempotently initialize schema and apply any unrecorded migrations."""
        self.init_schema(postgres_schema_sql=postgres_schema_sql)
        if not migrations:
            return []

        applied_now: list[str] = []
        with self.connection() as conn:
            existing_rows = conn.fetchall("SELECT version FROM schema_migrations")
            applied_versions = {str(r["version"]) for r in existing_rows}

        for version, name, sql in migrations:
            if version in applied_versions:
                continue
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            if self.is_postgres:
                with self.transaction() as conn:
                    already = conn.fetchone(
                        "SELECT version FROM schema_migrations WHERE version = ?",
                        (version,),
                    )
                    if already is not None:
                        continue
                    try:
                        conn.raw_conn.execute(sql)
                    except Exception as exc:
                        raise _map_db_exception(exc, "postgres") from exc
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, checksum) VALUES (?, ?, ?)",
                        (version, name, checksum),
                    )
            else:
                with self._lock:
                    raw = self._get_sqlite_conn()
                    db_conn = DBConnection(raw, "sqlite")
                    already = db_conn.fetchone(
                        "SELECT version FROM schema_migrations WHERE version = ?",
                        (version,),
                    )
                    if already is not None:
                        continue
                    try:
                        raw.executescript(sql)
                        raw.execute(
                            "INSERT INTO schema_migrations (version, name, checksum) VALUES (?, ?, ?)",
                            (version, name, checksum),
                        )
                    except sqlite3.Error as exc:
                        raise _map_db_exception(exc, "sqlite") from exc

            applied_versions.add(version)
            applied_now.append(version)
            _log_event(logging.INFO, "db_migration_applied", version=version, name=name, backend=self.backend)

        return applied_now

    def get_applied_migrations(self) -> list[dict[str, Any]]:
        """Return applied migrations ordered chronologically."""
        with self.connection() as conn:
            return conn.fetchall(
                "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY applied_at ASC, version ASC"
            )

    def ping(self) -> bool:
        """Verify database connectivity."""
        with self.connection() as conn:
            row = conn.fetchone("SELECT 1 AS ok")
            return bool(row and row.get("ok") == 1)

    def health_check(self) -> dict[str, Any]:
        """Return structured storage health status."""
        ok = self.ping()
        return {
            "status": "ok" if ok else "error",
            "storage": "postgres" if self.is_postgres else "sqlite-wal",
        }

    def close(self) -> None:
        """Close open pool or SQLite connection cleanly."""
        if self._pg_pool is not None:
            try:
                self._pg_pool.close()
            finally:
                self._pg_pool = None
        with self._lock:
            for read_conn in self._sqlite_read_conns:
                try:
                    read_conn.close()
                except sqlite3.Error:
                    pass
            self._sqlite_read_conns.clear()
            self._sqlite_read_local = threading.local()
            self._sqlite_wal_active = False
            if self._sqlite_conn is not None:
                try:
                    self._sqlite_conn.close()
                finally:
                    self._sqlite_conn = None
