"""Thin volunteer operations endpoints with canonical `/api/volunteer` and `/api/v1` aliases."""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status

from ..cache import CacheService
from ..config import Settings
from ..db import Database
from ..rate_limit import get_client_ip
from ..schemas import (
    AssignedGameItem,
    ParticipationSubmitRequest,
    ParticipationSubmitResponse,
    QRVerifyRequest,
    QRVerifyResponse,
    VolunteerHistoryResponse,
    VolunteerProfileResponse,
)
from ..security import (
    AuthenticatedUser,
    get_app_settings,
    get_db,
    require_not_audit_frozen,
    require_volunteer,
)
from ..services.audit_service import hash_ip, resolve_request_id
from ..services.volunteer_service import (
    get_assigned_games,
    get_volunteer_history,
    get_volunteer_profile,
    submit_participation,
    verify_qr_for_game,
)

router = APIRouter(tags=["Volunteers"])
_v2_router = APIRouter(prefix="/api/volunteer", tags=["Volunteers"])
_v1_router = APIRouter(prefix="/api/v1", tags=["Volunteers"])


def get_cache(request: Request) -> Optional[CacheService]:
    return getattr(request.app.state, "cache", None)


def _get_live_graph_hook(request: Request) -> Optional[Callable[[dict[str, Any]], None]]:
    live_graph = getattr(request.app.state, "live_graph", None)
    if live_graph is None:
        return None
    if callable(live_graph):
        return live_graph
    for attr in ("on_participation_recorded", "notify", "publish_event"):
        fn = getattr(live_graph, attr, None)
        if callable(fn):
            return fn
    return None


def _resolve_idempotency_key(request: Request, body_key: Optional[str]) -> str:
    header_raw = request.headers.get("idempotency-key")
    header_key = header_raw.strip() if header_raw is not None and header_raw.strip() else None
    clean_body_key = body_key.strip() if body_key is not None and body_key.strip() else None

    if header_key and clean_body_key and header_key != clean_body_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "IDEMPOTENCY_KEY_MISMATCH",
                "message": "Idempotency-Key header does not match body idempotency_key",
            },
        )
    effective = header_key or clean_body_key
    if not effective:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "Idempotency-Key header or idempotency_key field is required",
            },
        )
    return effective


@_v2_router.get("/profile", response_model=VolunteerProfileResponse)
@_v1_router.get("/volunteer/profile", response_model=VolunteerProfileResponse)
def read_volunteer_profile(
    user: AuthenticatedUser = Depends(require_volunteer),
    db: Database = Depends(get_db),
) -> VolunteerProfileResponse:
    return get_volunteer_profile(db, user)


@_v2_router.put("/profile")
@_v2_router.patch("/profile")
@_v1_router.put("/volunteer/profile")
@_v1_router.patch("/volunteer/profile")
def update_volunteer_profile_forbidden(
    user: AuthenticatedUser = Depends(require_volunteer),
    _: None = Depends(require_not_audit_frozen),
) -> None:
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "VOLUNTEER_PROFILE_LOCKED",
            "message": "Volunteer profile is locked and can only be edited by an administrator",
        },
    )


@_v2_router.get("/games", response_model=list[AssignedGameItem])
@_v1_router.get("/volunteers/me/games", response_model=list[AssignedGameItem])
@_v1_router.get("/volunteer/games", response_model=list[AssignedGameItem])
def list_assigned_games(
    user: AuthenticatedUser = Depends(require_volunteer),
    db: Database = Depends(get_db),
) -> list[AssignedGameItem]:
    return get_assigned_games(db, user.id)


@_v2_router.post("/qr/verify", response_model=QRVerifyResponse)
@_v1_router.post("/qr/verify", response_model=QRVerifyResponse)
def verify_qr(
    request: Request,
    payload: QRVerifyRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_not_audit_frozen),
    user: AuthenticatedUser = Depends(require_volunteer),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> QRVerifyResponse:
    request_id = resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    return verify_qr_for_game(
        db=db,
        volunteer_id=user.id,
        qr_token=payload.qr_token,
        game_id=payload.game_id,
        settings=settings,
        request_id=request_id,
        ip_hash=hash_ip(client_ip),
        background_tasks=background_tasks,
    )


@_v2_router.post("/participation", response_model=ParticipationSubmitResponse)
@_v1_router.post("/participation", response_model=ParticipationSubmitResponse)
def record_participation(
    request: Request,
    payload: ParticipationSubmitRequest,
    user: AuthenticatedUser = Depends(require_volunteer),
    _: None = Depends(require_not_audit_frozen),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> ParticipationSubmitResponse:
    request_id = resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    idempotency_key = _resolve_idempotency_key(request, payload.idempotency_key)
    return submit_participation(
        db=db,
        cache=cache,
        volunteer_id=user.id,
        qr_token=payload.qr_token,
        game_id=payload.game_id,
        result=payload.result,
        points=payload.points,
        idempotency_key=idempotency_key,
        notes=payload.notes,
        settings=settings,
        request_id=request_id,
        ip_hash=hash_ip(client_ip),
        endpoint="/api/volunteer/participation",
        live_graph_hook=_get_live_graph_hook(request),
        skip_freeze_check=True,
    )


@_v2_router.get("/history", response_model=VolunteerHistoryResponse)
@_v1_router.get("/volunteer/history", response_model=VolunteerHistoryResponse)
def read_volunteer_history(
    user: AuthenticatedUser = Depends(require_volunteer),
    db: Database = Depends(get_db),
) -> VolunteerHistoryResponse:
    return get_volunteer_history(db, user.id)


router.include_router(_v2_router)
router.include_router(_v1_router)
