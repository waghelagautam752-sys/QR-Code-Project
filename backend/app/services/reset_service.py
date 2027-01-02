"""High-safety System Reset Engine, pre-reset JSON backup, and scoped ACID wipes."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import textwrap
from typing import Any, Callable, Optional

from fastapi import HTTPException, status

from ..cache import CacheService
from ..config import Settings, get_settings, is_serverless_runtime
from ..db import DBConnection, Database
from ..middleware import IdempotencyService
from ..schemas import (
    AdminUserDirectoryItem,
    ResetCounts,
    ResetExecuteResponse,
    ResetOverviewResponse,
    ResetScope,
    ResetSnapshotItem,
)
from ..security import (
    AuthenticatedUser,
    invalidate_session_cache,
    invalidate_user_auth_cache,
    verify_and_consume_totp,
    verify_password,
)
from ..seed import (
    _seed_colleges_and_cc_codes,
    _seed_games,
    _seed_system_state,
)
from .audit_service import record_audit_event

logger = logging.getLogger("envision.reset")

ROOT_DIR = Path(__file__).resolve().parents[2]
RESET_SCOPES: tuple[ResetScope, ...] = ("scores_only", "users_only", "full_reset")

BACKUP_TABLES: tuple[str, ...] = (
    "schema_migrations",
    "colleges",
    "cc_codes",
    "users",
    "games",
    "volunteer_game_assignments",
    "participations",
    "score_adjustments",
    "qr_scan_events",
    "otp_challenges",
    "sessions",
    "idempotency_keys",
    "audit_logs",
    "system_state",
    "reset_snapshots",
)

_DEFAULT_IDEMPOTENCY = IdempotencyService()


def _log_reset_event(level: int, event: str, request_id: str = "", **fields: Any) -> None:
    logger.log(level, json.dumps({"event": event, "request_id": request_id, **fields}, default=str))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_compact_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _ensure_writable_backup_dir(candidate: Path) -> Path:
    fallback = Path(tempfile.gettempdir()) / "envision_backups"
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe_fd, probe_name = tempfile.mkstemp(prefix=".probe_", dir=str(candidate))
        os.close(probe_fd)
        try:
            os.unlink(probe_name)
        except OSError:
            pass
        return candidate
    except OSError as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "reset_backup_dir_fallback",
                    "requested_dir": str(candidate),
                    "fallback_dir": str(fallback),
                    "error": str(exc),
                }
            )
        )
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _resolve_backup_dir(
    db: Database,
    settings: Settings,
    explicit_dir: Optional[Path] = None,
) -> Path:
    if explicit_dir is not None:
        return _ensure_writable_backup_dir(Path(explicit_dir))
    env_dir = (os.getenv("ENVISION_BACKUP_DIR", "") or os.getenv("RESET_BACKUP_DIR", "")).strip()
    if env_dir:
        return _ensure_writable_backup_dir(Path(env_dir))
    if is_serverless_runtime(settings):
        return _ensure_writable_backup_dir(Path(tempfile.gettempdir()) / "envision_backups")
    if not db.is_postgres:
        sqlite_path = getattr(db, "_sqlite_path", "")
        if sqlite_path and sqlite_path != ":memory:":
            return _ensure_writable_backup_dir(Path(sqlite_path).resolve().parent / "backups")
        if settings.is_test:
            return _ensure_writable_backup_dir(Path(tempfile.gettempdir()) / "envision_test_backups")
    return _ensure_writable_backup_dir(ROOT_DIR / "backups")


def _fetch_directory_users_by_role(
    conn: DBConnection,
    role: str,
) -> list[AdminUserDirectoryItem]:
    user_rows = conn.fetchall(
        """
        SELECT
            u.id, u.email, u.full_name, u.role, u.phone, u.college_id,
            COALESCE(c.name, u.custom_college_name) AS college_name,
            COALESCE(c.cc_code, u.custom_cc_name) AS cc_code,
            u.static_qr_code, u.is_active, u.created_at
        FROM users u
        LEFT JOIN colleges c ON c.id = u.college_id
        WHERE u.role = ?
        ORDER BY u.id ASC
        """,
        (role,),
    )
    games_by_vol: dict[int, tuple[list[int], list[str]]] = {}
    if role == "volunteer":
        assign_rows = conn.fetchall(
            """
            SELECT vga.volunteer_id, g.id AS game_id, g.name AS game_name
            FROM volunteer_game_assignments vga
            JOIN games g ON g.id = vga.game_id
            ORDER BY g.name ASC
            """
        )
        for ar in assign_rows:
            vid = int(ar["volunteer_id"])
            g_ids, g_names = games_by_vol.setdefault(vid, ([], []))
            g_ids.append(int(ar["game_id"]))
            g_names.append(str(ar["game_name"]))

    items: list[AdminUserDirectoryItem] = []
    for r in user_rows:
        uid = int(r["id"])
        g_ids, g_names = games_by_vol.get(uid, ([], []))
        items.append(
            AdminUserDirectoryItem(
                id=uid,
                email=str(r["email"]),
                full_name=str(r["full_name"]),
                role=str(r["role"]),  # type: ignore[arg-type]
                phone=str(r["phone"]) if r.get("phone") else None,
                college_id=int(r["college_id"]) if r.get("college_id") is not None else None,
                college_name=str(r["college_name"]) if r.get("college_name") else None,
                cc_code=str(r["cc_code"]) if r.get("cc_code") else None,
                static_qr_code=str(r["static_qr_code"]) if r.get("static_qr_code") else None,
                assigned_game_ids=g_ids,
                assigned_game_names=g_names,
                is_active=bool(r["is_active"]),
                created_at=str(r["created_at"]),
            )
        )
    return items


def _collect_counts(conn: DBConnection) -> ResetCounts:
    row = conn.fetchone(
        """
        SELECT
            (SELECT COUNT(*) FROM colleges) AS colleges,
            (SELECT COUNT(*) FROM users WHERE role = 'student') AS students,
            (SELECT COUNT(*) FROM users WHERE role = 'volunteer') AS volunteers,
            (SELECT COUNT(*) FROM games) AS games,
            (SELECT COUNT(*) FROM participations) AS participations,
            (SELECT COUNT(*) FROM score_adjustments) AS score_adjustments,
            (SELECT COUNT(*) FROM qr_scan_events) AS qr_scan_events
        """
    )
    assert row is not None
    return ResetCounts(
        colleges=int(row["colleges"]),
        students=int(row["students"]),
        volunteers=int(row["volunteers"]),
        games=int(row["games"]),
        participations=int(row["participations"]),
        score_adjustments=int(row["score_adjustments"]),
        qr_scan_events=int(row["qr_scan_events"]),
    )


def get_reset_overview(db: Database) -> ResetOverviewResponse:
    """Return full Student & Volunteer directories, table counts, and recent reset snapshots."""
    with db.connection() as conn:
        students = _fetch_directory_users_by_role(conn, "student")
        volunteers = _fetch_directory_users_by_role(conn, "volunteer")
        counts = _collect_counts(conn)
        snap_rows = conn.fetchall(
            """
            SELECT id, scope, backup_filename, backup_sha256, executed_by, created_at
            FROM reset_snapshots
            ORDER BY id DESC
            LIMIT 20
            """
        )

    snapshots = [
        ResetSnapshotItem(
            id=int(r["id"]),
            scope=str(r["scope"]),  # type: ignore[arg-type]
            backup_filename=str(r["backup_filename"]),
            backup_sha256=str(r["backup_sha256"]),
            executed_by=int(r["executed_by"]),
            created_at=str(r["created_at"]),
        )
        for r in snap_rows
    ]
    return ResetOverviewResponse(
        students=students,
        volunteers=volunteers,
        counts=counts,
        recent_snapshots=snapshots,
    )


def _table_exists(conn: DBConnection, table: str) -> bool:
    if conn.backend == "postgres":
        row = conn.fetchone("SELECT to_regclass(?) AS reg", (f"public.{table}",))
        return row is not None and row.get("reg") is not None
    row = conn.fetchone(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    return row is not None


_OMITTED_BACKUP_FIELDS: dict[str, tuple[str, ...]] = {
    "users": ("password_hash", "totp_secret", "qr_secret"),
    "sessions": ("refresh_token_hash",),
}


def _strip_backup_secrets(table: str, row: dict[str, Any]) -> dict[str, Any]:
    sensitive = _OMITTED_BACKUP_FIELDS.get(table)
    if not sensitive:
        return row
    cleaned = dict(row)
    for col in sensitive:
        cleaned.pop(col, None)
    return cleaned


def _build_snapshot_payload_from_conn(
    conn: DBConnection,
    *,
    actor: Optional[AuthenticatedUser] = None,
    scope: Optional[str] = None,
) -> tuple[dict[str, Any], bytes, str]:
    table_counts: dict[str, int] = {}
    tables_buf = io.BytesIO()
    tables_buf.write(b'  "tables": {\n')

    # Single-pass streaming over sorted tables so each table's rows are freed
    # immediately after hashing and JSON serialization (never held twice in RAM).
    tables_hasher = hashlib.sha256()
    tables_hasher.update(b"{")
    sorted_tables = sorted(BACKUP_TABLES)

    for idx, table in enumerate(sorted_tables):
        if _table_exists(conn, table):
            rows = conn.fetchall(f"SELECT * FROM {table}")
            if table in _OMITTED_BACKUP_FIELDS:
                rows = [_strip_backup_secrets(table, r) for r in rows]
        else:
            rows = []

        table_counts[table] = len(rows)

        if idx > 0:
            tables_hasher.update(b",")
        tables_hasher.update(f'"{table}":'.encode("utf-8"))
        canonical_chunk = json.dumps(
            rows, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        tables_hasher.update(canonical_chunk)
        del canonical_chunk

        rows_indented = textwrap.indent(json.dumps(rows, indent=2, default=str), "    ").lstrip()
        del rows

        suffix = b",\n" if idx < len(sorted_tables) - 1 else b"\n"
        tables_buf.write(f'    "{table}": '.encode("utf-8"))
        tables_buf.write(rows_indented.encode("utf-8"))
        tables_buf.write(suffix)
        del rows_indented

    tables_hasher.update(b"}")
    tables_buf.write(b"  }\n}")
    tables_sha256 = tables_hasher.hexdigest()

    metadata = {
        "project": "Envision",
        "format_version": "1.0",
        "storage": conn.backend,
        "generated_at": _utc_now_iso(),
        "generated_by": (
            {"id": actor.id, "email": actor.email, "role": actor.role}
            if actor is not None
            else None
        ),
        "scope": scope,
        "table_counts": table_counts,
        "tables_sha256": tables_sha256,
    }
    meta_indented = textwrap.indent(json.dumps(metadata, indent=2, default=str), "  ").lstrip()

    out_buf = io.BytesIO()
    out_buf.write(b'{\n  "metadata": ')
    out_buf.write(meta_indented.encode("utf-8"))
    out_buf.write(b",\n")
    out_buf.write(tables_buf.getvalue())
    tables_buf.close()

    payload_bytes = out_buf.getvalue()
    out_buf.close()
    file_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    return {}, payload_bytes, file_sha256


def build_backup_snapshot(
    db: Database,
    *,
    actor: Optional[AuthenticatedUser] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> tuple[str, bytes, str]:
    """Generate a complete JSON snapshot of all tables + SHA-256 checksum."""
    ts = _utc_compact_ts()
    filename = f"envision-backup-{ts}.json"

    with db.transaction() as conn:
        _, payload_bytes, file_sha256 = _build_snapshot_payload_from_conn(conn, actor=actor)
        if actor is not None:
            record_audit_event(
                conn,
                request_id=request_id,
                actor_id=actor.id,
                actor_role=actor.role,
                action="RESET_BACKUP_DOWNLOADED",
                entity_type="backup",
                entity_id=filename,
                outcome="success",
                ip_hash=ip_hash,
                details={"backup_filename": filename, "backup_sha256": file_sha256},
            )

    _log_reset_event(
        logging.INFO,
        "reset_backup_generated",
        request_id=request_id,
        actor_id=actor.id if actor else None,
        backup_filename=filename,
        backup_sha256=file_sha256,
        bytes_len=len(payload_bytes),
    )
    return filename, payload_bytes, file_sha256


def _write_backup_file_atomic(backup_dir: Path, filename: str, payload_bytes: bytes) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    target_path = (backup_dir / filename).resolve()
    resolved_dir = backup_dir.resolve()
    if resolved_dir not in target_path.parents:
        raise ValueError("Invalid backup filename path traversal detected")

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(resolved_dir))
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target_path


def _record_rejected_reset(
    db: Database,
    *,
    admin: AuthenticatedUser,
    scope: str,
    reason_code: str,
    request_id: str,
    ip_hash: str,
) -> None:
    try:
        with db.transaction() as conn:
            record_audit_event(
                conn,
                request_id=request_id,
                actor_id=admin.id,
                actor_role=admin.role,
                action="SYSTEM_RESET_REJECTED",
                entity_type="system",
                entity_id=scope,
                outcome="failure",
                reason_code=reason_code,
                ip_hash=ip_hash,
                details={"scope": scope},
            )
    except Exception as exc:
        _log_reset_event(
            logging.WARNING,
            "reset_rejection_audit_failed",
            request_id=request_id,
            reason_code=reason_code,
            error=str(exc),
        )


def _count_rows(conn: DBConnection, table: str, where_sql: str = "", params: tuple[Any, ...] = ()) -> int:
    sql = f"SELECT COUNT(*) AS cnt FROM {table}"
    if where_sql:
        sql = f"{sql} WHERE {where_sql}"
    row = conn.fetchone(sql, params)
    return int(row["cnt"]) if row is not None else 0


def _delete_and_count(conn: DBConnection, table: str, where_sql: str = "", params: tuple[Any, ...] = ()) -> int:
    count = _count_rows(conn, table, where_sql=where_sql, params=params)
    if count == 0:
        return 0
    if where_sql:
        conn.execute(f"DELETE FROM {table} WHERE {where_sql}", params)
    else:
        conn.execute(f"DELETE FROM {table}")
    return count


def _disable_immutability_triggers_for_reset(conn: DBConnection) -> None:
    if conn.backend == "postgres":
        conn.execute("ALTER TABLE score_adjustments DISABLE TRIGGER trg_score_adjustments_immutable")
        conn.execute("ALTER TABLE audit_logs DISABLE TRIGGER trg_audit_logs_immutable")
    else:
        conn.execute("DROP TRIGGER IF EXISTS trg_score_adjustments_no_delete")
        conn.execute("DROP TRIGGER IF EXISTS trg_audit_logs_no_update")


def _restore_immutability_triggers_after_reset(conn: DBConnection) -> None:
    if conn.backend == "postgres":
        conn.execute("ALTER TABLE score_adjustments ENABLE TRIGGER trg_score_adjustments_immutable")
        conn.execute("ALTER TABLE audit_logs ENABLE TRIGGER trg_audit_logs_immutable")
    else:
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_score_adjustments_no_delete
            BEFORE DELETE ON score_adjustments
            BEGIN
                SELECT RAISE(ABORT, 'Table score_adjustments is immutable: DELETE is not permitted');
            END;
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
            BEFORE UPDATE ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'Table audit_logs is immutable: UPDATE is not permitted');
            END;
            """
        )


def _reset_sqlite_autoincrement(conn: DBConnection, tables: tuple[str, ...]) -> None:
    if conn.backend != "sqlite":
        return
    seq_exists = conn.fetchone(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
    )
    if seq_exists is None:
        return
    placeholders = ", ".join(["?"] * len(tables))
    conn.execute(f"DELETE FROM sqlite_sequence WHERE name IN ({placeholders})", tables)


def _notify_live_graph_after_reset(
    *,
    live_graph: Any,
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]],
    scope: str,
    request_id: str,
) -> None:
    payload = {"event": "system_reset", "scope": scope, "request_id": request_id}
    if live_graph is not None:
        force_refresh = getattr(live_graph, "get_snapshot_with_version_sync", None)
        if callable(force_refresh):
            try:
                force_refresh(force=True, request_id=request_id)
                return
            except Exception as exc:
                _log_reset_event(
                    logging.WARNING,
                    "reset_live_graph_refresh_error",
                    request_id=request_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        for attr in ("notify_dirty", "on_participation_recorded", "notify", "publish_event"):
            fn = getattr(live_graph, attr, None)
            if callable(fn):
                try:
                    fn(payload)
                    return
                except Exception as exc:
                    _log_reset_event(
                        logging.WARNING,
                        "reset_live_graph_hook_error",
                        request_id=request_id,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
    if callable(live_graph_hook):
        try:
            live_graph_hook(payload)
        except Exception as exc:
            _log_reset_event(
                logging.WARNING,
                "reset_live_graph_callback_error",
                request_id=request_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )


def execute_reset(
    db: Database,
    admin: AuthenticatedUser,
    *,
    scope: str,
    password: str,
    totp_code: Optional[str] = None,
    confirmation_phrase: str,
    settings: Optional[Settings] = None,
    cache: Optional[CacheService] = None,
    live_graph: Any = None,
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]] = None,
    backup_dir: Optional[Path] = None,
    require_totp_for_reset: Optional[bool] = None,
    idempotency_key: Optional[str] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> ResetExecuteResponse:
    """Verify Admin re-auth + TOTP + phrase, create server backup, and run scoped ACID wipe."""
    cfg = settings or get_settings()
    clean_scope = str(scope or "").strip().lower()
    if clean_scope not in RESET_SCOPES:
        _record_rejected_reset(
            db,
            admin=admin,
            scope=clean_scope or "unknown",
            reason_code="INVALID_RESET_SCOPE",
            request_id=request_id,
            ip_hash=ip_hash,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_RESET_SCOPE",
                "message": "scope must be 'scores_only', 'users_only', or 'full_reset'",
            },
        )

    expected_phrase = f"CONFIRM RESET {clean_scope.upper()}"
    if not hmac.compare_digest(str(confirmation_phrase or "").strip(), expected_phrase):
        _record_rejected_reset(
            db,
            admin=admin,
            scope=clean_scope,
            reason_code="INVALID_CONFIRMATION_PHRASE",
            request_id=request_id,
            ip_hash=ip_hash,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_CONFIRMATION_PHRASE",
                "message": f"confirmation_phrase must match '{expected_phrase}'",
            },
        )

    totp_required = (
        bool(require_totp_for_reset)
        if require_totp_for_reset is not None
        else bool(getattr(cfg, "require_totp_for_reset", _parse_bool_env("REQUIRE_TOTP_FOR_RESET", False)))
    )

    with db.connection() as conn:
        admin_row = conn.fetchone(
            "SELECT id, email, password_hash, totp_secret, is_active, role FROM users WHERE id = ?",
            (admin.id,),
        )

    if admin_row is None or not bool(admin_row["is_active"]) or str(admin_row["role"]) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Active administrator account required"},
        )

    if not verify_password(str(password or ""), str(admin_row["password_hash"])):
        _record_rejected_reset(
            db,
            admin=admin,
            scope=clean_scope,
            reason_code="INVALID_PASSWORD",
            request_id=request_id,
            ip_hash=ip_hash,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "INVALID_PASSWORD", "message": "Invalid administrator password"},
        )

    enrolled_totp_secret = str(admin_row.get("totp_secret") or "").strip()
    if totp_required and not enrolled_totp_secret:
        _record_rejected_reset(
            db,
            admin=admin,
            scope=clean_scope,
            reason_code="TOTP_ENROLLMENT_REQUIRED",
            request_id=request_id,
            ip_hash=ip_hash,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "TOTP_ENROLLMENT_REQUIRED",
                "message": "Admin TOTP 2FA must be enrolled before executing system reset",
            },
        )

    if enrolled_totp_secret or totp_required:
        clean_totp = str(totp_code or "").strip().replace(" ", "")
        if not clean_totp:
            _record_rejected_reset(
                db,
                admin=admin,
                scope=clean_scope,
                reason_code="TOTP_REQUIRED",
                request_id=request_id,
                ip_hash=ip_hash,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "TOTP_REQUIRED", "message": "Valid 6-digit TOTP code is required"},
            )
        if not verify_and_consume_totp(db, admin.id, enrolled_totp_secret, clean_totp):
            _record_rejected_reset(
                db,
                admin=admin,
                scope=clean_scope,
                reason_code="INVALID_TOTP",
                request_id=request_id,
                ip_hash=ip_hash,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "INVALID_TOTP", "message": "Invalid TOTP verification code"},
            )

    resolved_backup_dir = _resolve_backup_dir(db, cfg, explicit_dir=backup_dir)
    idem_actor = f"admin:{admin.id}"
    idem_endpoint = "/api/admin/reset/execute"
    idem_payload_hash = (
        _DEFAULT_IDEMPOTENCY.compute_payload_hash({"scope": clean_scope, "confirmation_phrase": expected_phrase})
        if idempotency_key
        else ""
    )

    written_backup_path: Optional[Path] = None
    deleted_session_ids: list[str] = []
    deleted_user_ids: list[int] = []
    response_obj: Optional[ResetExecuteResponse] = None

    try:
        with db.transaction() as conn:
            if idempotency_key:
                replay = _DEFAULT_IDEMPOTENCY.check(
                    conn,
                    actor_key=idem_actor,
                    endpoint=idem_endpoint,
                    key=idempotency_key,
                    payload_hash=idem_payload_hash,
                )
                if replay is not None:
                    return ResetExecuteResponse(**replay.response_body)

            # Lock executing admin inside ACID tx
            locked_admin = conn.fetchone_for_update("SELECT id, email, role FROM users WHERE id = ?", (admin.id,))
            if locked_admin is None or str(locked_admin["role"]) != "admin":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "FORBIDDEN", "message": "Active administrator account required"},
                )

            # 1. Generate & write pre-reset server backup artifact BEFORE wiping
            ts_compact = _utc_compact_ts()
            backup_filename = f"envision-backup-{ts_compact}-{clean_scope}-{secrets.token_hex(3)}.json"
            _, backup_bytes, backup_sha256 = _build_snapshot_payload_from_conn(
                conn,
                actor=admin,
                scope=clean_scope,
            )
            written_backup_path = _write_backup_file_atomic(
                resolved_backup_dir,
                backup_filename,
                backup_bytes,
            )
            del backup_bytes

            # 2. Record snapshot row
            snapshot_id = conn.insert_and_get_id(
                """
                INSERT INTO reset_snapshots (scope, backup_filename, backup_sha256, executed_by)
                VALUES (?, ?, ?, ?)
                """,
                (clean_scope, backup_filename, backup_sha256, admin.id),
            )

            # Identify preserved admin IDs (always preserve root admin + executing admin)
            admin_rows = conn.fetchall(
                "SELECT id FROM users WHERE role = 'admin' OR LOWER(email) = 'admin@envision.edu' OR id = ?",
                (admin.id,),
            )
            preserved_admin_ids = sorted({int(r["id"]) for r in admin_rows})
            preserved_placeholders = ", ".join(["?"] * len(preserved_admin_ids))
            preserved_tuple = tuple(preserved_admin_ids)

            if clean_scope in ("users_only", "full_reset"):
                sess_rows = conn.fetchall(
                    f"SELECT id FROM sessions WHERE user_id NOT IN ({preserved_placeholders})",
                    preserved_tuple,
                )
                deleted_session_ids = [str(r["id"]) for r in sess_rows]
                user_rows = conn.fetchall(
                    f"SELECT id FROM users WHERE id NOT IN ({preserved_placeholders})",
                    preserved_tuple,
                )
                deleted_user_ids = [int(r["id"]) for r in user_rows]

            # 3. Execute scoped wipe inside same ACID tx
            deleted_counts: dict[str, int] = {}
            _disable_immutability_triggers_for_reset(conn)
            try:
                deleted_counts["score_adjustments"] = _delete_and_count(conn, "score_adjustments")
                deleted_counts["participations"] = _delete_and_count(conn, "participations")
                deleted_counts["qr_scan_events"] = _delete_and_count(conn, "qr_scan_events")

                if clean_scope in ("users_only", "full_reset"):
                    deleted_counts["volunteer_game_assignments"] = _delete_and_count(
                        conn, "volunteer_game_assignments"
                    )
                    deleted_counts["otp_challenges"] = _delete_and_count(conn, "otp_challenges")
                    deleted_counts["sessions"] = _delete_and_count(
                        conn,
                        "sessions",
                        where_sql=f"user_id NOT IN ({preserved_placeholders})",
                        params=preserved_tuple,
                    )
                    deleted_counts["users"] = _delete_and_count(
                        conn,
                        "users",
                        where_sql=f"id NOT IN ({preserved_placeholders})",
                        params=preserved_tuple,
                    )

                if clean_scope == "full_reset":
                    deleted_counts["idempotency_keys"] = _delete_and_count(
                        conn,
                        "idempotency_keys",
                        where_sql="actor_key != 'otp_vtok' AND key NOT LIKE 'otp_vtok:%'",
                    )
                    deleted_counts["cc_codes"] = _delete_and_count(conn, "cc_codes")
                    deleted_counts["colleges"] = _delete_and_count(conn, "colleges")
                    deleted_counts["games"] = _delete_and_count(conn, "games")
                    conn.execute(
                        "DELETE FROM system_state WHERE key = ?",
                        ("audit_mode",),
                    )
                    _reset_sqlite_autoincrement(conn, ("colleges", "cc_codes", "games"))
                    _seed_colleges_and_cc_codes(conn)
                    _seed_games(conn)
                    _seed_system_state(conn)
            finally:
                _restore_immutability_triggers_after_reset(conn)

            # 4. Write surviving SYSTEM_RESET audit entry
            executed_at = _utc_now_iso()
            record_audit_event(
                conn,
                request_id=request_id,
                actor_id=admin.id,
                actor_role=admin.role,
                action="SYSTEM_RESET",
                entity_type="system",
                entity_id=str(snapshot_id),
                outcome="success",
                ip_hash=ip_hash,
                details={
                    "scope": clean_scope,
                    "backup_filename": backup_filename,
                    "backup_sha256": backup_sha256,
                    "deleted_counts": deleted_counts,
                    "preserved_admin_ids": preserved_admin_ids,
                },
            )

            response_obj = ResetExecuteResponse(
                executed=True,
                scope=clean_scope,  # type: ignore[arg-type]
                backup_filename=backup_filename,
                backup_sha256=backup_sha256,
                deleted_counts=deleted_counts,
                executed_at=executed_at,
            )

            if idempotency_key:
                _DEFAULT_IDEMPOTENCY.save(
                    conn,
                    actor_key=idem_actor,
                    endpoint=idem_endpoint,
                    key=idempotency_key,
                    payload_hash=idem_payload_hash,
                    status_code=200,
                    response_body=response_obj.model_dump(),
                )
    except Exception:
        if written_backup_path is not None and written_backup_path.exists():
            try:
                written_backup_path.unlink()
            except OSError:
                pass
        raise

    # 5. Post-commit cache, session, and live_graph invalidation
    for sid in deleted_session_ids:
        invalidate_session_cache(sid, mark_revoked=True)
    for uid in deleted_user_ids:
        invalidate_user_auth_cache(uid)

    if cache is not None:
        cache.invalidate_competition_caches()

    _notify_live_graph_after_reset(
        live_graph=live_graph,
        live_graph_hook=live_graph_hook,
        scope=clean_scope,
        request_id=request_id,
    )

    assert response_obj is not None
    _log_reset_event(
        logging.INFO,
        "system_reset_executed",
        request_id=request_id,
        admin_id=admin.id,
        scope=clean_scope,
        backup_filename=response_obj.backup_filename,
        backup_sha256=response_obj.backup_sha256,
        deleted_counts=response_obj.deleted_counts,
    )
    return response_obj
