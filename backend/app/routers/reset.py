"""Thin Admin Reset Console router (`/api/admin/reset` & `/api/v1/admin/reset`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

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


@_v2_router.post("", deprecated=True)
@_v1_router.post("", deprecated=True)
def quick_reset_preserve_admins(
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, str]:
    """Deprecated unsafe zero-reauth reset endpoint. Use POST /api/admin/reset/execute."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "code": "ENDPOINT_DEPRECATED",
            "message": (
                "The legacy zero-reauth reset endpoint has been disabled for safety. "
                "Use POST /api/admin/reset/execute with scope, password, confirmation_phrase, "
                "and optional totp_code."
            ),
        },
    )


router.include_router(_v2_router)
router.include_router(_v1_router)
