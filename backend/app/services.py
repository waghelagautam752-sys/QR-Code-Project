"""Core business logic, scoring engine, audit logging, and cache invalidation for Envision."""

import json
from typing import Any, Optional
from fastapi import HTTPException, status

from .cache import CacheService
from .db import Database, DuplicateRecordError
from .schemas import (
    AdminDashboardSummary,
    AuditLogItem,
    CollegeScoreItem,
    IndividualParticipationRecord,
    ParticipationSubmitResponse,
    QRVerifyResponse,
    WinnerDeterminationResponse,
)

POINTS_BY_RESULT: dict[str, int] = {
    "winner": 10,
    "participant": 5,
}

RESULT_LABELS: dict[str, str] = {
    "winner": "Winner",
    "participant": "Participated",
}

TIE_BREAKING_RULE = (
    "Tie detected at highest cumulative points. Administrators must apply the official "
    "Envision tie-breaking policy (e.g., total game wins, head-to-head review, or announce "
    "joint college winners)."
)


def _write_audit_log(
    conn: Any,
    actor_id: Optional[int],
    action: str,
    entity_type: str,
    entity_id: Optional[int],
    details: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, details)
        VALUES (?, ?, ?, ?, ?)
        """,
        (actor_id, action, entity_type, entity_id, json.dumps(details)),
    )


def verify_volunteer_game_assignment(conn: Any, volunteer_id: int, game_id: int) -> dict[str, Any]:
    game = conn.fetchone(
        "SELECT id, name, category, description, is_active FROM games WHERE id = ?",
        (game_id,),
    )
    if game is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Game not found")
    if not bool(game["is_active"]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Game is not active")

    assignment = conn.fetchone(
        """
        SELECT id FROM volunteer_game_assignments
        WHERE volunteer_id = ? AND game_id = ?
        """,
        (volunteer_id, game_id),
    )
    if assignment is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Volunteer is not assigned to this game",
        )
    return game


def verify_qr_for_game(
    db: Database,
    volunteer_id: int,
    qr_token: str,
    game_id: int,
) -> QRVerifyResponse:
    with db.connection() as conn:
        game = verify_volunteer_game_assignment(conn, volunteer_id, game_id)
        student = conn.fetchone(
            """
            SELECT u.id, u.full_name, u.is_active, c.name AS college_name
            FROM users u
            JOIN colleges c ON c.id = u.college_id
            WHERE u.qr_token = ? AND u.role = 'student'
            """,
            (qr_token.strip(),),
        )
        if student is None or not bool(student["is_active"]):
            return QRVerifyResponse(
                valid=False,
                eligible=False,
                game_id=int(game["id"]),
                game_name=game["name"],
                message="Invalid or inactive student QR pass",
            )

        existing = conn.fetchone(
            """
            SELECT id, result, is_valid
            FROM participations
            WHERE student_id = ? AND game_id = ?
            """,
            (student["id"], game_id),
        )
        if existing is not None:
            return QRVerifyResponse(
                valid=True,
                eligible=False,
                student_name=student["full_name"],
                college_name=student["college_name"],
                game_id=int(game["id"]),
                game_name=game["name"],
                already_participated=True,
                existing_result=RESULT_LABELS[existing["result"]],  # type: ignore[arg-type]
                message="Student has already participated in this game",
            )

        return QRVerifyResponse(
            valid=True,
            eligible=True,
            student_name=student["full_name"],
            college_name=student["college_name"],
            game_id=int(game["id"]),
            game_name=game["name"],
            already_participated=False,
            message="Student verified and eligible to participate",
        )


def submit_participation(
    db: Database,
    cache: CacheService,
    volunteer_id: int,
    qr_token: str,
    game_id: int,
    result: str,
    idempotency_key: str,
    notes: str = "",
) -> ParticipationSubmitResponse:
    if result not in POINTS_BY_RESULT:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid game result")

    authoritative_points = POINTS_BY_RESULT[result]
    clean_token = qr_token.strip()
    clean_idem = idempotency_key.strip()

    with db.transaction() as conn:
        game = verify_volunteer_game_assignment(conn, volunteer_id, game_id)

        # Idempotency check
        existing_idem = conn.fetchone(
            """
            SELECT p.id, p.result, p.points, u.full_name AS student_name, c.name AS college_name
            FROM participations p
            JOIN users u ON u.id = p.student_id
            JOIN colleges c ON c.id = u.college_id
            WHERE p.idempotency_key = ?
            """,
            (clean_idem,),
        )
        if existing_idem is not None:
            return ParticipationSubmitResponse(
                participation_id=int(existing_idem["id"]),
                student_name=existing_idem["student_name"],
                college_name=existing_idem["college_name"],
                game_name=game["name"],
                result=RESULT_LABELS[existing_idem["result"]],  # type: ignore[arg-type]
                points_awarded=int(existing_idem["points"]),
                idempotent_replay=True,
                message="Participation already recorded for this idempotency key",
            )

        # Serialize concurrent submissions for the same student on PostgreSQL.
        # The UNIQUE(student_id, game_id) constraint remains the authoritative guard.
        student_lock = " FOR UPDATE OF u" if db.is_postgres else ""
        student = conn.fetchone(
            f"""
            SELECT u.id, u.full_name, u.college_id, u.is_active, c.name AS college_name
            FROM users u
            JOIN colleges c ON c.id = u.college_id
            WHERE u.qr_token = ? AND u.role = 'student'
            {student_lock}
            """,
            (clean_token,),
        )
        if student is None or not bool(student["is_active"]):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invalid or inactive student QR pass",
            )

        try:
            participation_id = conn.insert_and_get_id(
                """
                INSERT INTO participations
                    (student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(student["id"]),
                    game_id,
                    volunteer_id,
                    result,
                    authoritative_points,
                    1 if not db.is_postgres else True,
                    clean_idem,
                    notes.strip(),
                ),
            )
        except DuplicateRecordError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Duplicate participation: student has already participated in this game",
            )

        _write_audit_log(
            conn,
            actor_id=volunteer_id,
            action="PARTICIPATION_RECORDED",
            entity_type="participation",
            entity_id=participation_id,
            details={
                "student_id": int(student["id"]),
                "college_id": int(student["college_id"]),
                "game_id": game_id,
                "result": result,
                "points": authoritative_points,
                "idempotency_key": clean_idem,
            },
        )

    cache.invalidate_competition_caches()

    return ParticipationSubmitResponse(
        participation_id=participation_id,
        student_name=student["full_name"],
        college_name=student["college_name"],
        game_name=game["name"],
        result=RESULT_LABELS[result],  # type: ignore[arg-type]
        points_awarded=authoritative_points,
        idempotent_replay=False,
        message=f"Recorded {RESULT_LABELS[result]} (+{authoritative_points} pts) for {student['college_name']}",
    )


def compute_college_leaderboard(
    db: Database,
    cache: CacheService,
) -> tuple[list[CollegeScoreItem], bool]:
    cache_key = "envision:admin:college_leaderboard"
    cached_data = cache.get_json(cache_key)
    if cached_data is not None:
        return [CollegeScoreItem(**item) for item in cached_data], True

    valid_literal = "TRUE" if db.is_postgres else "1"
    with db.connection() as conn:
        rows = conn.fetchall(
            f"""
            SELECT
                c.id AS college_id,
                c.name AS college_name,
                c.code AS college_code,
                COALESCE(SUM(CASE WHEN p.is_valid = {valid_literal} THEN p.points ELSE 0 END), 0) AS total_points,
                COUNT(DISTINCT CASE WHEN p.is_valid = {valid_literal} THEN p.student_id END) AS total_participating_students,
                COUNT(CASE WHEN p.is_valid = {valid_literal} THEN p.id END) AS total_game_participations
            FROM colleges c
            LEFT JOIN users u ON u.college_id = c.id AND u.role = 'student'
            LEFT JOIN participations p ON p.student_id = u.id
            GROUP BY c.id, c.name, c.code
            ORDER BY total_points DESC, total_game_participations DESC, c.name ASC
            """
        )

    # Standard competition ranking (1, 1, 3 on ties)
    leaderboard: list[CollegeScoreItem] = []
    prev_points: Optional[int] = None
    current_rank = 0
    for idx, row in enumerate(rows, start=1):
        pts = int(row["total_points"])
        if prev_points is None or pts != prev_points:
            current_rank = idx
            prev_points = pts
        leaderboard.append(
            CollegeScoreItem(
                college_id=int(row["college_id"]),
                college_name=row["college_name"],
                college_code=row["college_code"],
                total_points=pts,
                total_participating_students=int(row["total_participating_students"]),
                total_game_participations=int(row["total_game_participations"]),
                rank=current_rank,
            )
        )

    cache.set_json(cache_key, [item.model_dump() for item in leaderboard])
    return leaderboard, False


def determine_winner(leaderboard: list[CollegeScoreItem]) -> WinnerDeterminationResponse:
    if not leaderboard or max(c.total_points for c in leaderboard) == 0:
        return WinnerDeterminationResponse(
            status="no_scores",
            is_tie=False,
            highest_points=0,
            winning_college=None,
            tied_colleges=[],
            tie_breaking_rule=TIE_BREAKING_RULE,
            message="No valid college scores have been recorded yet.",
        )

    highest = max(c.total_points for c in leaderboard)
    leaders = [c for c in leaderboard if c.total_points == highest]
    if len(leaders) > 1:
        names = ", ".join(c.college_name for c in leaders)
        return WinnerDeterminationResponse(
            status="tie",
            is_tie=True,
            highest_points=highest,
            winning_college=None,
            tied_colleges=leaders,
            tie_breaking_rule=TIE_BREAKING_RULE,
            message=f"Tie at {highest} points between: {names}.",
        )

    winner = leaders[0]
    return WinnerDeterminationResponse(
        status="winner_declared",
        is_tie=False,
        highest_points=highest,
        winning_college=winner,
        tied_colleges=[],
        tie_breaking_rule=TIE_BREAKING_RULE,
        message=f"{winner.college_name} leads with {highest} points.",
    )


def get_admin_dashboard(db: Database, cache: CacheService) -> AdminDashboardSummary:
    leaderboard, lb_cached = compute_college_leaderboard(db, cache)
    winner = determine_winner(leaderboard)

    stats_key = "envision:admin:event_stats"
    stats = cache.get_json(stats_key)
    stats_cached = stats is not None

    if stats is None:
        valid_literal = "TRUE" if db.is_postgres else "1"
        with db.connection() as conn:
            row = conn.fetchone(
                f"""
                SELECT
                    (SELECT COUNT(*) FROM colleges) AS total_colleges,
                    (SELECT COUNT(*) FROM users WHERE role = 'student') AS total_students,
                    (SELECT COUNT(*) FROM games) AS total_games,
                    (SELECT COUNT(*) FROM participations WHERE is_valid = {valid_literal}) AS total_participations,
                    (SELECT COALESCE(SUM(points), 0) FROM participations WHERE is_valid = {valid_literal}) AS total_points
                """
            )
        stats = {
            "total_colleges": int(row["total_colleges"]),  # type: ignore[index]
            "total_students": int(row["total_students"]),  # type: ignore[index]
            "total_games": int(row["total_games"]),  # type: ignore[index]
            "total_participations": int(row["total_participations"]),  # type: ignore[index]
            "total_points": int(row["total_points"]),  # type: ignore[index]
        }
        cache.set_json(stats_key, stats)

    leading_colleges = (
        winner.tied_colleges
        if winner.is_tie
        else ([winner.winning_college] if winner.winning_college is not None else [])
    )

    return AdminDashboardSummary(
        total_participating_colleges=stats["total_colleges"],
        total_registered_students=stats["total_students"],
        total_games=stats["total_games"],
        total_participation_records=stats["total_participations"],
        total_points_distributed=stats["total_points"],
        current_leading_colleges=leading_colleges,
        is_tie=winner.is_tie,
        winner_status=winner,
        college_leaderboard=leaderboard,
        cached=lb_cached and stats_cached,
    )


def get_admin_individual_records(db: Database) -> list[IndividualParticipationRecord]:
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT
                p.id AS participation_id,
                s.id AS student_id,
                s.full_name AS student_name,
                s.email AS student_email,
                c.name AS college_name,
                g.id AS game_id,
                g.name AS game_name,
                p.result,
                p.points,
                p.is_valid,
                v.full_name AS volunteer_name,
                p.notes,
                p.created_at,
                p.updated_at
            FROM participations p
            JOIN users s ON s.id = p.student_id
            JOIN colleges c ON c.id = s.college_id
            JOIN games g ON g.id = p.game_id
            JOIN users v ON v.id = p.volunteer_id
            ORDER BY p.created_at DESC, p.id DESC
            """
        )
    return [
        IndividualParticipationRecord(
            participation_id=int(r["participation_id"]),
            student_id=int(r["student_id"]),
            student_name=r["student_name"],
            student_email=r["student_email"],
            college_name=r["college_name"],
            game_id=int(r["game_id"]),
            game_name=r["game_name"],
            result=r["result"],
            points=int(r["points"]),
            is_valid=bool(r["is_valid"]),
            volunteer_name=r["volunteer_name"],
            notes=r["notes"],
            created_at=str(r["created_at"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    ]


def correct_participation(
    db: Database,
    cache: CacheService,
    admin_id: int,
    participation_id: int,
    is_valid: Optional[bool],
    result: Optional[str],
    notes: Optional[str],
) -> IndividualParticipationRecord:
    with db.transaction() as conn:
        existing = conn.fetchone(
            "SELECT * FROM participations WHERE id = ?",
            (participation_id,),
        )
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participation record not found")

        new_result = result if result is not None else existing["result"]
        if new_result not in POINTS_BY_RESULT:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid result value")
        new_points = POINTS_BY_RESULT[new_result]
        new_is_valid = bool(existing["is_valid"]) if is_valid is None else is_valid
        new_notes = existing["notes"] if notes is None else notes.strip()

        valid_val = new_is_valid if db.is_postgres else (1 if new_is_valid else 0)
        now_expr = "NOW()" if db.is_postgres else "datetime('now')"

        conn.execute(
            f"""
            UPDATE participations
            SET result = ?, points = ?, is_valid = ?, notes = ?, updated_at = {now_expr}
            WHERE id = ?
            """,
            (new_result, new_points, valid_val, new_notes, participation_id),
        )

        _write_audit_log(
            conn,
            actor_id=admin_id,
            action="PARTICIPATION_UPDATED",
            entity_type="participation",
            entity_id=participation_id,
            details={
                "previous_result": existing["result"],
                "previous_points": int(existing["points"]),
                "previous_is_valid": bool(existing["is_valid"]),
                "new_result": new_result,
                "new_points": new_points,
                "new_is_valid": new_is_valid,
                "notes": new_notes,
            },
        )

    cache.invalidate_competition_caches()
    records = [r for r in get_admin_individual_records(db) if r.participation_id == participation_id]
    return records[0]


def get_audit_logs(db: Database, limit: int = 100) -> list[AuditLogItem]:
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT a.id, u.full_name AS actor_name, a.action, a.entity_type, a.entity_id, a.details, a.created_at
            FROM audit_logs a
            LEFT JOIN users u ON u.id = a.actor_id
            ORDER BY a.id DESC
            LIMIT ?
            """,
            (limit,),
        )
    items: list[AuditLogItem] = []
    for r in rows:
        raw_details = r["details"]
        parsed = raw_details if isinstance(raw_details, dict) else json.loads(raw_details or "{}")
        items.append(
            AuditLogItem(
                id=int(r["id"]),
                actor_name=r["actor_name"],
                action=r["action"],
                entity_type=r["entity_type"],
                entity_id=r["entity_id"],
                details=parsed,
                created_at=str(r["created_at"]),
            )
        )
    return items
