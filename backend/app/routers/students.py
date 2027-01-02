"""Thin student portal endpoints — strictly scoped to the authenticated student."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from ..config import Settings
from ..db import Database
from ..schemas import (
    StudentParticipationItem,
    StudentParticipationListResponse,
    StudentProfileResponse,
    StudentQRResponse,
)
from ..security import AuthenticatedUser, get_app_settings, get_db, require_student
from ..services.qr_service import issue_student_qr

router = APIRouter(tags=["Students"])
_v2_router = APIRouter(prefix="/api/students", tags=["Students"])
_v1_router = APIRouter(prefix="/api/v1/students", tags=["Students"])

_PROFILE_POINTS_SQL = {
    True: (
        "SELECT COALESCE(SUM(points), 0) AS total_points "
        "FROM participations WHERE student_id = ? AND is_valid = TRUE"
    ),
    False: (
        "SELECT COALESCE(SUM(points), 0) AS total_points "
        "FROM participations WHERE student_id = ? AND is_valid = 1"
    ),
}

_PARTICIPATIONS_SQL = {
    True: (
        "SELECT p.id AS participation_id, p.game_id, g.name AS game_name, "
        "p.result, p.points, p.is_valid, p.created_at "
        "FROM participations p JOIN games g ON g.id = p.game_id "
        "WHERE p.student_id = ? AND p.is_valid = TRUE "
        "ORDER BY p.created_at DESC, p.id DESC"
    ),
    False: (
        "SELECT p.id AS participation_id, p.game_id, g.name AS game_name, "
        "p.result, p.points, p.is_valid, p.created_at "
        "FROM participations p JOIN games g ON g.id = p.game_id "
        "WHERE p.student_id = ? AND p.is_valid = 1 "
        "ORDER BY p.created_at DESC, p.id DESC"
    ),
}


def _student_college_name(user: AuthenticatedUser) -> str:
    college_name = (user.college_name or user.custom_college_name or "").strip()
    if not college_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "COLLEGE_NOT_ASSIGNED", "message": "Student has no assigned college"},
        )
    return college_name


@_v2_router.get("/me", response_model=StudentProfileResponse)
@_v1_router.get("/me", response_model=StudentProfileResponse)
def get_my_profile(
    user: AuthenticatedUser = Depends(require_student),
    db: Database = Depends(get_db),
) -> StudentProfileResponse:
    college_name = _student_college_name(user)
    with db.connection() as conn:
        row = conn.fetchone(_PROFILE_POINTS_SQL[db.is_postgres], (user.id,))
    return StudentProfileResponse(
        id=user.id,
        student_name=user.full_name,
        email=user.email,
        phone=user.phone,
        college_id=user.college_id,
        college_name=college_name,
        cc_code=user.cc_code,
        total_points=int(row["total_points"]) if row is not None else 0,
    )


@_v2_router.get("/me/qr", response_model=StudentQRResponse)
@_v1_router.get("/me/qr", response_model=StudentQRResponse)
def get_my_qr(
    user: AuthenticatedUser = Depends(require_student),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> StudentQRResponse:
    return issue_student_qr(db, user, settings=settings)


@_v2_router.get("/me/participation", response_model=StudentParticipationListResponse)
@_v1_router.get("/me/participation", response_model=StudentParticipationListResponse)
def get_my_participation(
    user: AuthenticatedUser = Depends(require_student),
    db: Database = Depends(get_db),
) -> StudentParticipationListResponse:
    with db.connection() as conn:
        rows = conn.fetchall(_PARTICIPATIONS_SQL[db.is_postgres], (user.id,))

    items: list[StudentParticipationItem] = []
    append_item = items.append
    total_points = 0
    for row in rows:
        points = int(row["points"])
        total_points += points
        append_item(
            StudentParticipationItem(
                participation_id=int(row["participation_id"]),
                game_id=int(row["game_id"]),
                game_name=str(row["game_name"]),
                result=str(row["result"]),  # type: ignore[arg-type]
                points_earned=points,
                is_valid=bool(row["is_valid"]),
                created_at=str(row["created_at"]),
            )
        )
    return StudentParticipationListResponse(
        student_name=user.full_name,
        college_name=user.college_name or user.custom_college_name or "",
        total_points=total_points,
        participations=items,
    )


router.include_router(_v2_router)
router.include_router(_v1_router)
