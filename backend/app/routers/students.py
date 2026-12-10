"""Student endpoints — strictly scoped to the authenticated student's own data."""

from fastapi import APIRouter, Depends, HTTPException, status

from ..db import Database
from ..schemas import (
    StudentParticipationItem,
    StudentParticipationListResponse,
    StudentProfileResponse,
    StudentQRResponse,
)
from ..security import AuthenticatedUser, get_db, require_student
from ..services import RESULT_LABELS

router = APIRouter(prefix="/api/v1/students", tags=["Students"])


@router.get("/me", response_model=StudentProfileResponse)
def get_my_profile(user: AuthenticatedUser = Depends(require_student)) -> StudentProfileResponse:
    if not user.college_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Student has no assigned college")
    return StudentProfileResponse(
        student_name=user.full_name,
        college_name=user.college_name,
        email=user.email,
    )


@router.get("/me/qr", response_model=StudentQRResponse)
def get_my_qr(user: AuthenticatedUser = Depends(require_student)) -> StudentQRResponse:
    if not user.college_name or not user.qr_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Student QR pass not configured")
    return StudentQRResponse(
        student_name=user.full_name,
        college_name=user.college_name,
        qr_token=user.qr_token,
    )


@router.get("/me/participation", response_model=StudentParticipationListResponse)
def get_my_participation(
    user: AuthenticatedUser = Depends(require_student),
    db: Database = Depends(get_db),
) -> StudentParticipationListResponse:
    valid_literal = "TRUE" if db.is_postgres else "1"
    with db.connection() as conn:
        rows = conn.fetchall(
            f"""
            SELECT g.name AS game_name, p.result, p.points, p.created_at
            FROM participations p
            JOIN games g ON g.id = p.game_id
            WHERE p.student_id = ? AND p.is_valid = {valid_literal}
            ORDER BY p.created_at DESC, p.id DESC
            """,
            (user.id,),
        )
    items = [
        StudentParticipationItem(
            game_name=row["game_name"],
            result=RESULT_LABELS[row["result"]],  # type: ignore[arg-type]
            points_earned=int(row["points"]),
            recorded_at=str(row["created_at"]),
        )
        for row in rows
    ]
    return StudentParticipationListResponse(
        student_name=user.full_name,
        college_name=user.college_name or "",
        participations=items,
    )
