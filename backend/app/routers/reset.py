"""Thin Admin Reset Console router (`/api/admin/reset` & `/api/v1/admin/reset`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Request, Response

from ..cache import CacheService
from ..config import Settings
from ..db import Database
from ..rate_limit import get_client_ip, limiter
from ..schemas import (
    ResetExecuteRequest,
    ResetExecuteResponse,
    ResetOverviewResponse,
)
from ..security import AuthenticatedUser, get_app_settings, get_db, require_admin
from ..services.audit_service import hash_ip, resolve_request_id
from ..services.reset_service import (
    build_backup_snapshot,
    execute_reset,
    get_reset_overview,
)

router = APIRouter(tags=["Reset"])
_v2_router = APIRouter(prefix="/api/admin/reset", tags=["Reset"])
_v1_router = APIRouter(prefix="/api/v1/admin/reset", tags=["Reset"])


def _get_cache(request: Request) -> Optional[CacheService]:
    return getattr(request.app.state, "cache", None)


def _get_live_graph(request: Request) -> Any:
    return getattr(request.app.state, "live_graph", None)


def _get_live_graph_hook(request: Request) -> Optional[Callable[[dict[str, Any]], None]]:
    live_graph = getattr(request.app.state, "live_graph", None)
    if live_graph is None:
        return None
    if callable(live_graph):
        return live_graph
    for attr in ("notify_dirty", "on_participation_recorded", "notify", "publish_event"):
        fn = getattr(live_graph, attr, None)
        if callable(fn):
            return fn
    return None


def _get_backup_dir(request: Request) -> Optional[Path]:
    raw = getattr(request.app.state, "backup_dir", None)
    return Path(raw) if raw is not None else None


def _ctx(request: Request, settings: Settings) -> tuple[str, str]:
    request_id = resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    return request_id, hash_ip(client_ip)


@_v2_router.get("/overview", response_model=ResetOverviewResponse)
@_v1_router.get("/overview", response_model=ResetOverviewResponse)
def reset_overview(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> ResetOverviewResponse:
    """Return full Student & Volunteer directories, table counts, and recent reset snapshots."""
    return get_reset_overview(db)


@_v2_router.get("/backup")
@_v1_router.get("/backup")
@limiter.limit("10/minute")
def download_reset_backup(
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    """Generate and stream a downloadable JSON backup snapshot of all tables with SHA-256."""
    request_id, ip_hash = _ctx(request, settings)
    filename, payload_bytes, file_sha256 = build_backup_snapshot(
        db,
        actor=admin,
        request_id=request_id,
        ip_hash=ip_hash,
    )
    return Response(
        content=payload_bytes,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Backup-SHA256": file_sha256,
            "Cache-Control": "no-store",
        },
    )


@_v2_router.post("/execute", response_model=ResetExecuteResponse)
@_v1_router.post("/execute", response_model=ResetExecuteResponse)
@limiter.limit("10/minute")
def reset_execute(
    request: Request,
    payload: ResetExecuteRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ResetExecuteResponse:
    """Execute a high-safety scoped reset after password + TOTP + exact confirmation phrase."""
    request_id, ip_hash = _ctx(request, settings)
    idem_key = request.headers.get("idempotency-key")
    require_totp = getattr(request.app.state, "require_totp_for_reset", None)
    return execute_reset(
        db=db,
        admin=admin,
        scope=payload.scope,
        password=payload.password,
        totp_code=payload.totp_code,
        confirmation_phrase=payload.confirmation_phrase,
        settings=settings,
        cache=_get_cache(request),
        live_graph=_get_live_graph(request),
        live_graph_hook=_get_live_graph_hook(request),
        backup_dir=_get_backup_dir(request),
        require_totp_for_reset=require_totp,
        idempotency_key=idem_key.strip() if idem_key and idem_key.strip() else None,
        request_id=request_id,
        ip_hash=ip_hash,
    )


@_v2_router.post("")
@_v1_router.post("")
def quick_reset_preserve_admins(
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    """Reset all site data (scores, logs, users, games, CC codes, colleges) while preserving admin accounts."""
    request_id, ip_hash = _ctx(request, settings)
    cache = _get_cache(request)
    from ..services.audit_service import record_audit_event
    from ..services.reset_service import _notify_live_graph_after_reset

    def _disable_all_immutability_triggers(conn: Any) -> None:
        if conn.backend == "postgres":
            conn.execute("ALTER TABLE score_adjustments DISABLE TRIGGER trg_score_adjustments_immutable")
            conn.execute("ALTER TABLE audit_logs DISABLE TRIGGER trg_audit_logs_immutable")
        else:
            conn.execute("DROP TRIGGER IF EXISTS trg_score_adjustments_no_update")
            conn.execute("DROP TRIGGER IF EXISTS trg_score_adjustments_no_delete")
            conn.execute("DROP TRIGGER IF EXISTS trg_audit_logs_no_update")
            conn.execute("DROP TRIGGER IF EXISTS trg_audit_logs_no_delete")

    def _restore_all_immutability_triggers(conn: Any) -> None:
        if conn.backend == "postgres":
            conn.execute("ALTER TABLE score_adjustments ENABLE TRIGGER trg_score_adjustments_immutable")
            conn.execute("ALTER TABLE audit_logs ENABLE TRIGGER trg_audit_logs_immutable")
        else:
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
                BEFORE UPDATE ON audit_logs
                BEGIN
                    SELECT RAISE(ABORT, 'Table audit_logs is immutable: UPDATE is not permitted');
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
                BEFORE DELETE ON audit_logs
                BEGIN
                    SELECT RAISE(ABORT, 'Table audit_logs is immutable: DELETE is not permitted');
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_score_adjustments_no_update
                BEFORE UPDATE ON score_adjustments
                BEGIN
                    SELECT RAISE(ABORT, 'Table score_adjustments is immutable: UPDATE is not permitted');
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_score_adjustments_no_delete
                BEFORE DELETE ON score_adjustments
                BEGIN
                    SELECT RAISE(ABORT, 'Table score_adjustments is immutable: DELETE is not permitted');
                END;
                """
            )

    with db.transaction() as conn:
        admin_rows = conn.fetchall(
            "SELECT id FROM users WHERE role = 'admin' OR LOWER(email) = 'admin@envision.edu' OR id = ?",
            (admin.id,),
        )
        preserved_ids = sorted({int(r["id"]) for r in admin_rows})
        placeholders = ", ".join(["?"] * len(preserved_ids))
        preserved_tuple = tuple(preserved_ids)

        _disable_all_immutability_triggers(conn)
        try:
            conn.execute("DELETE FROM score_adjustments")
            conn.execute("DELETE FROM participations")
            conn.execute("DELETE FROM qr_scan_events")
            conn.execute("DELETE FROM volunteer_game_assignments")
            conn.execute("DELETE FROM audit_logs")
            conn.execute("DELETE FROM otp_challenges")
            conn.execute("DELETE FROM pow_used_challenges")
            conn.execute("DELETE FROM idempotency_keys")
            conn.execute(f"DELETE FROM sessions WHERE user_id NOT IN ({placeholders})", preserved_tuple)
            conn.execute(f"DELETE FROM users WHERE id NOT IN ({placeholders})", preserved_tuple)
            # Detach preserved admin accounts from colleges so colleges can be wiped cleanly.
            conn.execute(
                f"UPDATE users SET college_id = NULL, custom_college_name = NULL WHERE id IN ({placeholders})",
                preserved_tuple,
            )
            conn.execute("DELETE FROM games")
            conn.execute("DELETE FROM cc_codes")
            conn.execute("DELETE FROM colleges")
        finally:
            _restore_all_immutability_triggers(conn)

        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="EVENT_DATA_RESET",
            entity_type="system",
            entity_id="all",
            outcome="success",
            ip_hash=ip_hash,
            details={"preserved_admins": len(preserved_ids), "scope": "full_preserve_admins"},
        )

    if cache is not None:
        cache.delete("envision:admin:dashboard")
        cache.delete("envision:public:colleges")
        invalidate_fn = getattr(cache, "invalidate_competition_caches", None)
        if callable(invalidate_fn):
            invalidate_fn()
    _notify_live_graph_after_reset(
        live_graph=_get_live_graph(request),
        live_graph_hook=_get_live_graph_hook(request),
        scope="full_preserve_admins",
        request_id=request_id,
    )
    return {
        "status": "ok",
        "message": "All site data reset successfully. Admin accounts were preserved.",
    }


router.include_router(_v2_router)
router.include_router(_v1_router)
