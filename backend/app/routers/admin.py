"""Admin endpoints — college rankings, scores, individual audit records, and winner/tie logic."""

import secrets
from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..cache import CacheService
from ..db import Database, DuplicateRecordError
from ..rate_limit import limiter
from ..schemas import (
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminDashboardSummary,
    AdminIndividualRecordsResponse,
    AssignedGameItem,
    AuditLogItem,
    CollegeLeaderboardResponse,
    CollegeScoreItem,
    IndividualParticipationRecord,
    ParticipationCorrectionRequest,
    WinnerDeterminationResponse,
)
from ..security import AuthenticatedUser, get_db, hash_password, require_admin, validate_college_email
from ..services import (
    compute_college_leaderboard,
    correct_participation,
    determine_winner,
    get_admin_dashboard,
    get_admin_individual_records,
    get_audit_logs,
)

router = APIRouter(prefix="/api/v1/admin", tags=["Admin"])


def get_cache(request: Request) -> CacheService:
    return request.app.state.cache


@router.get("/colleges/scores", response_model=list[CollegeScoreItem])
def get_college_scores(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> list[CollegeScoreItem]:
    leaderboard, _ = compute_college_leaderboard(db, cache)
    return leaderboard


@router.get("/leaderboard/colleges", response_model=CollegeLeaderboardResponse)
def get_college_leaderboard(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> CollegeLeaderboardResponse:
    leaderboard, cached = compute_college_leaderboard(db, cache)
    return CollegeLeaderboardResponse(colleges=leaderboard, cached=cached)


@router.get("/leaderboard/students", response_model=AdminIndividualRecordsResponse)
def get_individual_student_records(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> AdminIndividualRecordsResponse:
    records = get_admin_individual_records(db)
    return AdminIndividualRecordsResponse(records=records)


@router.get("/winner", response_model=WinnerDeterminationResponse)
def get_winner(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> WinnerDeterminationResponse:
    leaderboard, _ = compute_college_leaderboard(db, cache)
    return determine_winner(leaderboard)


@router.get("/dashboard", response_model=AdminDashboardSummary)
def get_dashboard(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> AdminDashboardSummary:
    return get_admin_dashboard(db, cache)


@router.patch("/participation/{participation_id}", response_model=IndividualParticipationRecord)
@limiter.limit("30/minute")
def update_participation_record(
    request: Request,
    participation_id: int,
    payload: ParticipationCorrectionRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> IndividualParticipationRecord:
    return correct_participation(
        db=db,
        cache=cache,
        admin_id=admin.id,
        participation_id=participation_id,
        is_valid=payload.is_valid,
        result=payload.result,
        notes=payload.notes,
    )


@router.get("/audit-logs", response_model=list[AuditLogItem])
def list_audit_logs(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> list[AuditLogItem]:
    return get_audit_logs(db)


@router.get("/games", response_model=list[AssignedGameItem])
def list_all_games(
    _: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
) -> list[AssignedGameItem]:
    with db.connection() as conn:
        rows = conn.fetchall("SELECT id AS game_id, name AS game_name, category, description FROM games ORDER BY name ASC")
    return [
        AssignedGameItem(
            game_id=int(r["game_id"]),
            game_name=r["game_name"],
            category=r["category"],
            description=r["description"],
        )
        for r in rows
    ]


@router.post("/users", response_model=AdminCreateUserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
def admin_create_user(
    request: Request,
    payload: AdminCreateUserRequest,
    admin: AuthenticatedUser = Depends(require_admin),
    db: Database = Depends(get_db),
    cache: CacheService = Depends(get_cache),
) -> AdminCreateUserResponse:
    email = validate_college_email(payload.email)
    pw_hash = hash_password(payload.password)

    with db.transaction() as conn:
        college_name = None
        qr_token = None
        if payload.role == "student":
            if payload.college_id is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="college_id is required for students")
            college = conn.fetchone("SELECT id, name, code FROM colleges WHERE id = ?", (payload.college_id,))
            if college is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="College not found")
            college_name = college["name"]
            qr_token = f"ENV-{college['code']}-{secrets.token_hex(3).upper()}"

        try:
            user_id = conn.insert_and_get_id(
                """
                INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (email, payload.full_name.strip(), pw_hash, payload.role, payload.college_id if payload.role == "student" else None, qr_token),
            )
        except DuplicateRecordError:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

        assigned_ids: list[int] = []
        if payload.role == "volunteer" and payload.game_ids:
            for gid in payload.game_ids:
                game = conn.fetchone("SELECT id FROM games WHERE id = ?", (gid,))
                if game is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Game {gid} not found")
                conn.execute(
                    "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
                    (user_id, gid),
                )
                assigned_ids.append(gid)

    cache.invalidate_competition_caches()
    return AdminCreateUserResponse(
        id=user_id,
        email=email,
        full_name=payload.full_name.strip(),
        role=payload.role,
        college_name=college_name,
        qr_token=qr_token,
        assigned_game_ids=assigned_ids,
    )
