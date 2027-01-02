"""Thin admin control plane router exposing `/api/admin/*` and `/api/v1/admin/*` aliases."""

from __future__ import annotations

from functools import partial
import json
from typing import Any, Callable, Optional, Union

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field

from ..cache import CacheService
from ..config import Settings, is_serverless_runtime
from ..db import Database, DuplicateRecordError
from ..rate_limit import get_client_ip, limiter
from ..schemas import (
    AdminBootstrapResponse,
    AdminCCCodeCreateRequest,
    AdminCCCodeUpdateRequest,
    AdminCollegeCreateRequest,
    AdminCollegeUpdateRequest,
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminDashboardSummary,
    AdminGameCreateRequest,
    AdminGameItem,
    AdminGameUpdateRequest,
    AdminIndividualRecordsResponse,
    AdminUpdateUserRequest,
    AdminUserDirectoryItem,
    AdminUsersListResponse,
    AssignedGameItem,
    AuditLogsResponse,
    AuditModeResponse,
    AuditModeUpdateRequest,
    CCCodeOption,
    CollegeLeaderboardResponse,
    CollegeScoreItem,
    CSVImportResponse,
    IndividualParticipationRecord,
    ParticipationAdjustRequest,
    ParticipationCorrectionRequest,
    StrictSchema,
    TOTPConfirmRequest,
    TOTPConfirmResponse,
    TOTPSetupResponse,
    WinnerDeterminationResponse,
)
from ..security import AuthenticatedUser, enforce_not_audit_frozen, get_app_settings, get_db, require_admin
from ..services.admin_service import (
    AdminCollegeItem,
    AdminCollegeMergeResult,
    adjust_participation,
    confirm_admin_totp,
    correct_participation,
    create_or_toggle_cc_code,
    create_or_update_college,
    create_user,
    get_audit_mode,
    get_college_leaderboard,
    get_dashboard_summary,
    get_winner_status,
    import_users_csv,
    list_audit_logs,
    list_cc_codes,
    list_colleges,
    list_participations,
    list_users,
    set_audit_mode,
    setup_admin_totp,
    update_user,
)
from ..services.audit_service import hash_ip, record_audit_event, resolve_request_id

router = APIRouter(tags=["Admin"])
_v2_router = APIRouter(prefix="/api/admin", tags=["Admin"])
_v1_router = APIRouter(prefix="/api/v1/admin", tags=["Admin"])


class AdminCollegeMergeRequest(StrictSchema):
    target_college_id: int = Field(..., gt=0)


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


def _notify_live_graph(request: Request, payload: dict[str, Any]) -> None:
    hook = _get_live_graph_hook(request)
    if hook is not None:
        try:
            hook(payload)
        except Exception:
            pass


def _ctx(request: Request, settings: Settings) -> tuple[str, str]:
    request_id = resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    return request_id, hash_ip(client_ip)


# ---------------------------------------------------------------------------
# Bootstrap, Dashboard, Leaderboard & Winner/Tie Status
# ---------------------------------------------------------------------------
@_v2_router.get("/bootstrap", response_model=AdminBootstrapResponse)
@_v1_router.get("/bootstrap", response_model=AdminBootstrapResponse)
def get_admin_bootstrap(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminBootstrapResponse:
    colleges = [c.model_dump() for c in list_colleges(db)]
    games = _list_admin_games(db)
    cc_codes = list_cc_codes(db)
    dashboard = get_dashboard_summary(db, cache)
    audit_mode = get_audit_mode(db)
    redis_active = bool(cache is not None and cache.is_redis_active)
    health_summary = {
        "status": "ok",
        "database": "ok",
        "storage": "postgres" if db.is_postgres else "sqlite-wal",
        "cache": "redis" if redis_active else "memory",
        "database_active": True,
        "redis_active": redis_active,
        "serverless_polling": is_serverless_runtime(settings),
    }
    return AdminBootstrapResponse(
        colleges=colleges,
        games=games,
        cc_codes=cc_codes,
        dashboard=dashboard,
        audit_mode=audit_mode,
        health_summary=health_summary,
    )


@_v2_router.get("/dashboard", response_model=AdminDashboardSummary)
@_v1_router.get("/dashboard", response_model=AdminDashboardSummary)
def get_dashboard(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
) -> AdminDashboardSummary:
    return get_dashboard_summary(db, cache)


@_v2_router.get("/colleges/scores", response_model=list[CollegeScoreItem])
@_v1_router.get("/colleges/scores", response_model=list[CollegeScoreItem])
def get_college_scores(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
) -> list[CollegeScoreItem]:
    leaderboard, _ = get_college_leaderboard(db, cache)
    return leaderboard


@_v2_router.get("/leaderboard/colleges", response_model=CollegeLeaderboardResponse)
@_v1_router.get("/leaderboard/colleges", response_model=CollegeLeaderboardResponse)
def get_colleges_leaderboard(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
) -> CollegeLeaderboardResponse:
    leaderboard, cached = get_college_leaderboard(db, cache)
    return CollegeLeaderboardResponse(colleges=leaderboard, cached=cached)


@_v2_router.get("/winner", response_model=WinnerDeterminationResponse)
@_v1_router.get("/winner", response_model=WinnerDeterminationResponse)
def get_winner(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
) -> WinnerDeterminationResponse:
    leaderboard, _ = get_college_leaderboard(db, cache)
    return get_winner_status(leaderboard)


# ---------------------------------------------------------------------------
# All The Details & Score Adjustments Ledger
# ---------------------------------------------------------------------------
@_v2_router.get("/participations", response_model=AdminIndividualRecordsResponse)
@_v1_router.get("/participations", response_model=AdminIndividualRecordsResponse)
@_v2_router.get(
    "/leaderboard/students",
    response_model=AdminIndividualRecordsResponse,
    deprecated=True,
    include_in_schema=False,
)
@_v1_router.get(
    "/leaderboard/students",
    response_model=AdminIndividualRecordsResponse,
    deprecated=True,
    include_in_schema=False,
)
def get_participations_list(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    college_id: Optional[int] = Query(default=None, gt=0),
    game_id: Optional[int] = Query(default=None, gt=0),
    status_param: Optional[str] = Query(default=None, alias="status"),
    search: Optional[str] = Query(default=None, max_length=200),
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> AdminIndividualRecordsResponse:
    return list_participations(
        db,
        page=page,
        page_size=page_size,
        college_id=college_id,
        game_id=game_id,
        status_filter=status_param,
        search=search,
    )


@_v2_router.post("/participations/{participation_id}/adjust", response_model=IndividualParticipationRecord)
@_v1_router.post("/participations/{participation_id}/adjust", response_model=IndividualParticipationRecord)
@limiter.limit("60/minute")
def adjust_participation_record(
    request: Request,
    participation_id: int,
    payload: ParticipationAdjustRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> IndividualParticipationRecord:
    request_id, ip_hash = _ctx(request, settings)
    idem_key = request.headers.get("idempotency-key")
    return adjust_participation(
        db=db,
        cache=cache,
        admin_id=admin.id,
        participation_id=participation_id,
        action=payload.action,
        result=payload.result,
        reason=payload.reason,
        request_id=request_id,
        ip_hash=ip_hash,
        idempotency_key=idem_key,
        endpoint=f"/api/admin/participations/{participation_id}/adjust",
        live_graph_hook=_get_live_graph_hook(request),
    )


@_v2_router.patch("/participations/{participation_id}", response_model=IndividualParticipationRecord)
@_v1_router.patch("/participations/{participation_id}", response_model=IndividualParticipationRecord)
@_v2_router.patch(
    "/participation/{participation_id}",
    response_model=IndividualParticipationRecord,
    deprecated=True,
    include_in_schema=False,
)
@_v1_router.patch(
    "/participation/{participation_id}",
    response_model=IndividualParticipationRecord,
    deprecated=True,
    include_in_schema=False,
)
@limiter.limit("60/minute")
def patch_participation_record(
    request: Request,
    participation_id: int,
    payload: ParticipationCorrectionRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> IndividualParticipationRecord:
    request_id, ip_hash = _ctx(request, settings)
    return correct_participation(
        idempotency_key=request.headers.get("idempotency-key"),
        endpoint=f"/api/admin/participations/{participation_id}",
        db=db,
        cache=cache,
        admin_id=admin.id,
        participation_id=participation_id,
        is_valid=payload.is_valid,
        result=payload.result,
        notes=payload.notes,
        reason=payload.reason,
        request_id=request_id,
        ip_hash=ip_hash,
        live_graph_hook=_get_live_graph_hook(request),
    )


# ---------------------------------------------------------------------------
# Colleges ("Other" Custom College Approval/Merge) & CC Codes
# ---------------------------------------------------------------------------
@_v2_router.get("/colleges", response_model=list[AdminCollegeItem])
@_v1_router.get("/colleges", response_model=list[AdminCollegeItem])
def get_colleges(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> list[AdminCollegeItem]:
    return list_colleges(db)


@_v2_router.post("/colleges", response_model=AdminCollegeItem, status_code=status.HTTP_201_CREATED)
@_v1_router.post("/colleges", response_model=AdminCollegeItem, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
def post_college(
    request: Request,
    payload: AdminCollegeCreateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminCollegeItem:
    request_id, ip_hash = _ctx(request, settings)
    res = create_or_update_college(
        db=db,
        cache=cache,
        admin=admin,
        name=payload.name,
        code=payload.code,
        cc_code=payload.cc_code,
        approved=payload.approved,
        request_id=request_id,
        ip_hash=ip_hash,
    )
    assert isinstance(res, AdminCollegeItem)
    return res


@_v2_router.patch("/colleges/{college_id}", response_model=Union[AdminCollegeItem, AdminCollegeMergeResult])
@_v1_router.patch("/colleges/{college_id}", response_model=Union[AdminCollegeItem, AdminCollegeMergeResult])
@limiter.limit("30/minute")
def patch_college(
    request: Request,
    college_id: int,
    payload: AdminCollegeUpdateRequest,
    merge_into_college_id: Optional[int] = Query(default=None, gt=0),
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> Union[AdminCollegeItem, AdminCollegeMergeResult]:
    request_id, ip_hash = _ctx(request, settings)
    return create_or_update_college(
        db=db,
        cache=cache,
        admin=admin,
        college_id=college_id,
        name=payload.name,
        code=payload.code,
        cc_code=payload.cc_code,
        approved=payload.approved,
        merge_into_college_id=merge_into_college_id,
        request_id=request_id,
        ip_hash=ip_hash,
    )


@_v2_router.post("/colleges/{college_id}/merge", response_model=AdminCollegeMergeResult)
@_v1_router.post("/colleges/{college_id}/merge", response_model=AdminCollegeMergeResult)
@limiter.limit("20/minute")
def merge_college(
    request: Request,
    college_id: int,
    payload: AdminCollegeMergeRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminCollegeMergeResult:
    request_id, ip_hash = _ctx(request, settings)
    res = create_or_update_college(
        db=db,
        cache=cache,
        admin=admin,
        college_id=college_id,
        merge_into_college_id=payload.target_college_id,
        request_id=request_id,
        ip_hash=ip_hash,
    )
    assert isinstance(res, AdminCollegeMergeResult)
    return res


@_v2_router.delete("/colleges/{college_id}")
@_v1_router.delete("/colleges/{college_id}")
def admin_delete_college(
    request: Request,
    college_id: int,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Delete a college when no students are assigned to it."""
    request_id = resolve_request_id(request)
    ip_hash = hash_ip(get_client_ip(request, trusted_proxies=settings.trusted_proxies))
    with db.transaction() as conn:
        college = conn.fetchone("SELECT id, name, code FROM colleges WHERE id = ?", (int(college_id),))
        if college is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "College not found"},
            )
        ref_count = conn.fetchone(
            "SELECT COUNT(*) AS cnt FROM users WHERE college_id = ?",
            (int(college_id),),
        )
        if ref_count and int(ref_count["cnt"]) > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "COLLEGE_IN_USE",
                    "message": "Cannot delete college while students are registered under it",
                },
            )
        conn.execute("DELETE FROM colleges WHERE id = ?", (int(college_id),))
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="COLLEGE_DELETED",
            entity_type="college",
            entity_id=str(college_id),
            outcome="success",
            ip_hash=ip_hash,
            details={"name": college["name"], "code": college["code"]},
        )
    if cache is not None:
        cache.delete("envision:public:colleges")
        cache.delete("envision:admin:dashboard")
    return {"status": "deleted", "id": int(college_id), "message": f"Deleted college {college['name']}"}


@_v2_router.get("/cc-codes", response_model=list[CCCodeOption])
@_v1_router.get("/cc-codes", response_model=list[CCCodeOption])
def get_cc_codes(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> list[CCCodeOption]:
    return list_cc_codes(db)


@_v2_router.post("/cc-codes", response_model=CCCodeOption, status_code=status.HTTP_201_CREATED)
@_v1_router.post("/cc-codes", response_model=CCCodeOption, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
def post_cc_code(
    request: Request,
    payload: AdminCCCodeCreateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> CCCodeOption:
    request_id, ip_hash = _ctx(request, settings)
    return create_or_toggle_cc_code(
        db=db,
        admin=admin,
        code=payload.code,
        college_name=payload.college_name,
        is_active=payload.is_active,
        request_id=request_id,
        ip_hash=ip_hash,
        cache=cache,
    )


@_v2_router.patch("/cc-codes/{cc_id}", response_model=CCCodeOption)
@_v1_router.patch("/cc-codes/{cc_id}", response_model=CCCodeOption)
@limiter.limit("30/minute")
def patch_cc_code(
    request: Request,
    cc_id: int,
    payload: AdminCCCodeUpdateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> CCCodeOption:
    request_id, ip_hash = _ctx(request, settings)
    return create_or_toggle_cc_code(
        db=db,
        admin=admin,
        cc_id=cc_id,
        college_name=payload.college_name,
        is_active=payload.is_active,
        request_id=request_id,
        ip_hash=ip_hash,
        cache=cache,
    )


# ---------------------------------------------------------------------------
# Games CRUD (ported from frontend-dev-molten), Users & Bulk CSV Import
# ---------------------------------------------------------------------------
def _fetch_admin_game(conn: Any, game_id: int) -> AdminGameItem:
    r = conn.fetchone(
        """
        SELECT g.id AS game_id, g.name AS game_name, g.category, g.description,
               g.winner_points, g.participant_points, g.is_active,
               COALESCE(vga_agg.volunteer_count, 0) AS volunteer_count,
               COALESCE(p_agg.participation_count, 0) AS participation_count
        FROM games g
        LEFT JOIN (
            SELECT game_id, COUNT(*) AS volunteer_count
            FROM volunteer_game_assignments
            WHERE game_id = ?
            GROUP BY game_id
        ) vga_agg ON vga_agg.game_id = g.id
        LEFT JOIN (
            SELECT game_id, COUNT(*) AS participation_count
            FROM participations
            WHERE game_id = ?
            GROUP BY game_id
        ) p_agg ON p_agg.game_id = g.id
        WHERE g.id = ?
        """,
        (int(game_id), int(game_id), int(game_id)),
    )
    if r is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "GAME_NOT_FOUND", "message": "Game not found"},
        )
    return AdminGameItem(
        game_id=int(r["game_id"]),
        game_name=str(r["game_name"]),
        category=str(r["category"]),
        description=str(r["description"]),
        winner_points=int(r["winner_points"]),
        participant_points=int(r["participant_points"]),
        is_active=bool(r["is_active"]),
        volunteer_count=int(r["volunteer_count"]),
        participation_count=int(r["participation_count"]),
    )


def _list_admin_games(db: Database) -> list[AdminGameItem]:
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT g.id AS game_id, g.name AS game_name, g.category, g.description,
                   g.winner_points, g.participant_points, g.is_active,
                   COALESCE(vga_agg.volunteer_count, 0) AS volunteer_count,
                   COALESCE(p_agg.participation_count, 0) AS participation_count
            FROM games g
            LEFT JOIN (
                SELECT game_id, COUNT(*) AS volunteer_count
                FROM volunteer_game_assignments
                GROUP BY game_id
            ) vga_agg ON vga_agg.game_id = g.id
            LEFT JOIN (
                SELECT game_id, COUNT(*) AS participation_count
                FROM participations
                GROUP BY game_id
            ) p_agg ON p_agg.game_id = g.id
            ORDER BY g.name ASC
            """
        )
    return [
        AdminGameItem(
            game_id=int(r["game_id"]),
            game_name=str(r["game_name"]),
            category=str(r["category"]),
            description=str(r["description"]),
            winner_points=int(r["winner_points"]),
            participant_points=int(r["participant_points"]),
            is_active=bool(r["is_active"]),
            volunteer_count=int(r["volunteer_count"]),
            participation_count=int(r["participation_count"]),
        )
        for r in rows
    ]


@_v2_router.get("/games", response_model=list[AdminGameItem])
@_v1_router.get("/games", response_model=list[AdminGameItem])
def list_all_games(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> list[AdminGameItem]:
    return _list_admin_games(db)


@_v2_router.post("/games", response_model=AdminGameItem, status_code=status.HTTP_201_CREATED)
@_v1_router.post("/games", response_model=AdminGameItem, status_code=status.HTTP_201_CREATED)
def admin_create_game(
    request: Request,
    payload: AdminGameCreateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminGameItem:
    request_id = resolve_request_id(request)
    ip_hash = hash_ip(get_client_ip(request, trusted_proxies=settings.trusted_proxies))
    enforce_not_audit_frozen(
        db,
        actor_id=admin.id,
        actor_role="admin",
        request_id=request_id,
        ip_hash=ip_hash,
        endpoint=request.url.path,
        method=request.method,
    )
    name = payload.name.strip()
    category = payload.category.strip() or "General"
    description = payload.description.strip()
    if len(name) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_GAME_NAME", "message": "Game name must be at least 2 characters"},
        )
    with db.transaction() as conn:
        active_val: Any = bool(payload.is_active) if conn.backend == "postgres" else (1 if payload.is_active else 0)
        try:
            game_id = conn.insert_and_get_id(
                """
                INSERT INTO games (name, category, description, winner_points, participant_points, is_active)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name, category, description, int(payload.winner_points), int(payload.participant_points), active_val),
            )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "GAME_EXISTS", "message": "A game with this name already exists"},
            ) from exc
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role="admin",
            action="GAME_CREATED",
            entity_type="game",
            entity_id=str(game_id),
            outcome="success",
            ip_hash=ip_hash,
            details={
                "name": name,
                "category": category,
                "winner_points": int(payload.winner_points),
                "participant_points": int(payload.participant_points),
            },
        )
        item = _fetch_admin_game(conn, game_id)
    if cache is not None:
        cache.invalidate_competition_caches()
    _notify_live_graph(
        request,
        {"event": "game_created", "request_id": request_id, "game_id": item.game_id},
    )
    return item


@_v2_router.patch("/games/{game_id}", response_model=AdminGameItem)
@_v1_router.patch("/games/{game_id}", response_model=AdminGameItem)
def admin_update_game(
    request: Request,
    game_id: int,
    payload: AdminGameUpdateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminGameItem:
    request_id = resolve_request_id(request)
    ip_hash = hash_ip(get_client_ip(request, trusted_proxies=settings.trusted_proxies))
    enforce_not_audit_frozen(
        db,
        actor_id=admin.id,
        actor_role="admin",
        request_id=request_id,
        ip_hash=ip_hash,
        endpoint=request.url.path,
        method=request.method,
    )
    with db.transaction() as conn:
        existing = conn.fetchone_for_update(
            "SELECT id, name, category, description, winner_points, participant_points, is_active FROM games WHERE id = ?",
            (int(game_id),),
        )
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "GAME_NOT_FOUND", "message": "Game not found"},
            )
        new_name = payload.name.strip() if payload.name is not None else str(existing["name"])
        new_category = payload.category.strip() if payload.category is not None else str(existing["category"])
        new_desc = payload.description.strip() if payload.description is not None else str(existing["description"])
        new_wp = int(payload.winner_points) if payload.winner_points is not None else int(existing["winner_points"])
        new_pp = (
            int(payload.participant_points)
            if payload.participant_points is not None
            else int(existing["participant_points"])
        )
        new_active = bool(payload.is_active) if payload.is_active is not None else bool(existing["is_active"])
        if len(new_name) < 2:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_GAME_NAME", "message": "Game name must be at least 2 characters"},
            )
        if not new_category:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_CATEGORY", "message": "Category cannot be empty"},
            )
        active_val: Any = new_active if conn.backend == "postgres" else (1 if new_active else 0)
        try:
            conn.execute(
                """
                UPDATE games
                SET name = ?, category = ?, description = ?,
                    winner_points = ?, participant_points = ?, is_active = ?
                WHERE id = ?
                """,
                (new_name, new_category, new_desc, new_wp, new_pp, active_val, int(game_id)),
            )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "GAME_EXISTS", "message": "A game with this name already exists"},
            ) from exc
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role="admin",
            action="GAME_UPDATED",
            entity_type="game",
            entity_id=str(game_id),
            outcome="success",
            ip_hash=ip_hash,
            details={"name": new_name, "category": new_category, "is_active": new_active},
        )
        item = _fetch_admin_game(conn, game_id)
    if cache is not None:
        cache.invalidate_competition_caches()
    _notify_live_graph(
        request,
        {"event": "game_updated", "request_id": request_id, "game_id": item.game_id},
    )
    return item


@_v2_router.delete("/games/{game_id}")
@_v1_router.delete("/games/{game_id}")
def admin_delete_game(
    request: Request,
    game_id: int,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    request_id = resolve_request_id(request)
    ip_hash = hash_ip(get_client_ip(request, trusted_proxies=settings.trusted_proxies))
    enforce_not_audit_frozen(
        db,
        actor_id=admin.id,
        actor_role="admin",
        request_id=request_id,
        ip_hash=ip_hash,
        endpoint=request.url.path,
        method=request.method,
    )
    with db.transaction() as conn:
        existing = conn.fetchone_for_update("SELECT id, name, category FROM games WHERE id = ?", (int(game_id),))
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "GAME_NOT_FOUND", "message": "Game not found"},
            )
        cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM participations WHERE game_id = ?", (int(game_id),))
        if cnt and int(cnt["cnt"]) > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "GAME_HAS_PARTICIPATIONS",
                    "message": "Cannot delete game while participation records exist",
                },
            )
        conn.execute("DELETE FROM volunteer_game_assignments WHERE game_id = ?", (int(game_id),))
        conn.execute("DELETE FROM games WHERE id = ?", (int(game_id),))
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role="admin",
            action="GAME_DELETED",
            entity_type="game",
            entity_id=str(game_id),
            outcome="success",
            ip_hash=ip_hash,
            details={"name": str(existing["name"]), "category": str(existing["category"])},
        )
    if cache is not None:
        cache.invalidate_competition_caches()
    _notify_live_graph(
        request,
        {"event": "game_deleted", "request_id": request_id, "game_id": int(game_id)},
    )
    return {"status": "deleted", "id": int(game_id)}


@_v2_router.get("/users", response_model=AdminUsersListResponse)
@_v1_router.get("/users", response_model=AdminUsersListResponse)
def get_users_directory(
    role: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> AdminUsersListResponse:
    return list_users(db, role=role, search=search, limit=limit, offset=offset)


@_v2_router.post("/users", response_model=AdminCreateUserResponse, status_code=status.HTTP_201_CREATED)
@_v1_router.post("/users", response_model=AdminCreateUserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
def admin_create_user(
    request: Request,
    payload: AdminCreateUserRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminCreateUserResponse:
    request_id, ip_hash = _ctx(request, settings)
    return create_user(
        idempotency_key=request.headers.get("idempotency-key"),
        endpoint="/api/admin/users",
        db=db,
        cache=cache,
        admin=admin,
        payload=payload,
        settings=settings,
        request_id=request_id,
        ip_hash=ip_hash,
    )


@_v2_router.patch("/users/{user_id}", response_model=AdminUserDirectoryItem)
@_v1_router.patch("/users/{user_id}", response_model=AdminUserDirectoryItem)
@limiter.limit("30/minute")
def admin_update_user(
    request: Request,
    user_id: int,
    payload: AdminUpdateUserRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AdminUserDirectoryItem:
    request_id, ip_hash = _ctx(request, settings)
    return update_user(
        db=db,
        cache=cache,
        admin=admin,
        user_id=user_id,
        payload=payload,
        settings=settings,
        request_id=request_id,
        ip_hash=ip_hash,
    )


async def _extract_csv_text(request: Request) -> str:
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        raw_bytes = await request.body()
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_JSON", "message": "Invalid JSON body"},
            ) from exc
        if not isinstance(data, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_JSON", "message": "JSON body must be an object with 'csv'"},
            )
        csv_val = data.get("csv") if "csv" in data else data.get("csv_text")
        if not isinstance(csv_val, str):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "MISSING_CSV", "message": "Field 'csv' or 'csv_text' is required"},
            )
        return csv_val

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file") or form.get("csv")
        if upload is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "MISSING_CSV", "message": "Multipart field 'file' or 'csv' is required"},
            )
        if isinstance(upload, str):
            return upload
        raw_upload = await upload.read()
        return raw_upload.decode("utf-8", errors="replace")

    raw_bytes = await request.body()
    return raw_bytes.decode("utf-8", errors="replace")


@_v2_router.delete("/users/{user_id}")
@_v1_router.delete("/users/{user_id}")
def admin_delete_user(
    request: Request,
    user_id: int,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Delete a volunteer/student account, or deactivate if referenced by immutable logs."""
    request_id = resolve_request_id(request)
    ip_hash = hash_ip(get_client_ip(request, trusted_proxies=settings.trusted_proxies))
    if int(user_id) == int(admin.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "CANNOT_DELETE_SELF", "message": "You cannot delete your own admin account"},
        )
    deactivated_only = False
    with db.transaction() as conn:
        target = conn.fetchone(
            "SELECT id, full_name, email, role FROM users WHERE id = ?",
            (int(user_id),),
        )
        if target is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "User not found"},
            )
        if target["role"] == "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "Cannot delete an admin account"},
            )
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
        conn.execute("DELETE FROM volunteer_game_assignments WHERE volunteer_id = ?", (int(user_id),))
        has_refs = (
            int((conn.fetchone("SELECT COUNT(*) AS c FROM participations WHERE volunteer_id = ? OR student_id = ?", (int(user_id), int(user_id))) or {"c": 0})["c"]) > 0
            or int((conn.fetchone("SELECT COUNT(*) AS c FROM qr_scan_events WHERE volunteer_id = ? OR student_id = ?", (int(user_id), int(user_id))) or {"c": 0})["c"]) > 0
            or int((conn.fetchone("SELECT COUNT(*) AS c FROM audit_logs WHERE actor_id = ?", (int(user_id),)) or {"c": 0})["c"]) > 0
        )
        if has_refs:
            deactivated_only = True
            conn.execute("UPDATE users SET is_active = FALSE WHERE id = ?", (int(user_id),))
        else:
            conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="USER_DEACTIVATED" if deactivated_only else "USER_DELETED",
            entity_type="user",
            entity_id=str(user_id),
            outcome="success",
            ip_hash=ip_hash,
            details={"name": target["full_name"], "email": target["email"], "role": target["role"]},
        )
    if cache is not None:
        cache.delete("envision:admin:dashboard")
    return {
        "status": "deactivated" if deactivated_only else "deleted",
        "id": int(user_id),
        "message": (
            f"Deactivated {target['full_name']} (past scan logs preserved)."
            if deactivated_only
            else f"Deleted {target['full_name']}."
        ),
    }


@_v2_router.post("/users/import-csv", response_model=CSVImportResponse)
@_v1_router.post("/users/import-csv", response_model=CSVImportResponse)
@limiter.limit("10/minute")
async def admin_import_users_csv(
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> CSVImportResponse:
    request_id, ip_hash = _ctx(request, settings)
    csv_text = await _extract_csv_text(request)
    return await anyio.to_thread.run_sync(
        partial(
            import_users_csv,
            db=db,
            cache=cache,
            admin=admin,
            csv_text=csv_text,
            settings=settings,
            request_id=request_id,
            ip_hash=ip_hash,
        )
    )


# ---------------------------------------------------------------------------
# Audit Logs, Audit Mode Freeze & Admin TOTP 2FA
# ---------------------------------------------------------------------------
@_v2_router.get("/audit-logs", response_model=AuditLogsResponse)
@_v1_router.get("/audit-logs", response_model=AuditLogsResponse)
def get_audit_logs(
    cursor: Optional[int] = Query(default=None, gt=0),
    limit: int = Query(default=50, ge=1, le=200),
    actor_id: Optional[int] = Query(default=None, gt=0),
    action: Optional[str] = Query(default=None, max_length=64),
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> AuditLogsResponse:
    return list_audit_logs(
        db,
        cursor=cursor,
        limit=limit,
        actor_id=actor_id,
        action=action,
    )


@_v2_router.get("/system/audit-mode", response_model=AuditModeResponse)
@_v1_router.get("/system/audit-mode", response_model=AuditModeResponse)
def read_audit_mode(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> AuditModeResponse:
    return get_audit_mode(db)


@_v2_router.post("/system/audit-mode", response_model=AuditModeResponse)
@_v1_router.post("/system/audit-mode", response_model=AuditModeResponse)
@limiter.limit("20/minute")
def update_audit_mode(
    request: Request,
    payload: AuditModeUpdateRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: Optional[CacheService] = Depends(get_cache),
    settings: Settings = Depends(get_app_settings),
) -> AuditModeResponse:
    request_id, ip_hash = _ctx(request, settings)
    return set_audit_mode(
        db=db,
        admin=admin,
        enabled=payload.enabled,
        read_only_freeze=payload.read_only_freeze,
        request_id=request_id,
        ip_hash=ip_hash,
        cache=cache,
    )


@_v2_router.get("/totp/setup", response_model=TOTPSetupResponse)
@_v1_router.get("/totp/setup", response_model=TOTPSetupResponse)
def admin_totp_setup(
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TOTPSetupResponse:
    request_id, ip_hash = _ctx(request, settings)
    return setup_admin_totp(
        db=db,
        admin=admin,
        settings=settings,
        request_id=request_id,
        ip_hash=ip_hash,
    )


@_v2_router.post("/totp/confirm", response_model=TOTPConfirmResponse)
@_v1_router.post("/totp/confirm", response_model=TOTPConfirmResponse)
@limiter.limit("10/minute")
def admin_totp_confirm(
    request: Request,
    payload: TOTPConfirmRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TOTPConfirmResponse:
    request_id, ip_hash = _ctx(request, settings)
    return confirm_admin_totp(
        db=db,
        admin=admin,
        code=payload.code,
        request_id=request_id,
        ip_hash=ip_hash,
    )


router.include_router(_v2_router)
router.include_router(_v1_router)
