"""Admin control plane, immutable score adjustment ledger, registry, and audit service."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import logging
import re
import secrets
from typing import Any, Callable, Optional, Union

from fastapi import HTTPException, status
from pydantic import Field

from ..cache import PUBLIC_COLLEGES_CACHE_KEY, CacheService
from ..config import Settings, get_settings
from ..db import DBConnection, Database, DuplicateRecordError
from ..middleware import IdempotencyService
from ..schemas import (
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminDashboardSummary,
    AdminIndividualRecordsResponse,
    AdminUpdateUserRequest,
    AdminUserDirectoryItem,
    AdminUsersListResponse,
    AuditLogItem,
    AuditLogsResponse,
    AuditModeResponse,
    CCCodeOption,
    CollegeScoreItem,
    CSVImportResponse,
    CSVImportRowError,
    IndividualParticipationRecord,
    StrictSchema,
    TOTPConfirmResponse,
    TOTPSetupResponse,
    VolunteerScanCountItem,
    WinnerDeterminationResponse,
)
from ..security import (
    AuthenticatedUser,
    generate_totp_secret,
    hash_password,
    invalidate_session_cache,
    invalidate_user_auth_cache,
    revoke_all_user_sessions,
    totp_uri,
    validate_college_email,
    verify_and_consume_totp,
    verify_totp,
)
from ..seed import generate_qr_secret, generate_static_qr_code
from .audit_service import record_audit_event

try:
    from ..engine.session_store import SESSION_STORE
except ImportError:
    SESSION_STORE = None  # type: ignore[assignment]

logger = logging.getLogger("envision.admin")

MAX_CSV_IMPORT_ROWS = 2000

TIE_BREAKING_RULE = (
    "Tie detected at highest cumulative points. Administrators must apply the official "
    "Envision tie-breaking policy (e.g., total game wins, head-to-head review, or announce "
    "joint college winners)."
)

DEFAULT_POINTS_BY_RESULT: dict[str, int] = {
    "winner": 10,
    "participant": 5,
}

_DEFAULT_IDEMPOTENCY_SERVICE = IdempotencyService()
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


class AdminCollegeItem(StrictSchema):
    """Admin college directory entry including custom/approval state."""

    id: int
    name: str
    code: str
    cc_code: Optional[str] = None
    is_custom: bool = False
    approved: bool = True
    created_at: str = ""


class AdminCollegeMergeResult(StrictSchema):
    """Outcome of merging a custom college into a canonical college."""

    merged: bool = True
    source_college_id: int
    source_college_name: str
    target_college_id: int
    target_college_name: str
    reassigned_students: int = 0


def _true_literal(conn_or_db: Any) -> str:
    is_pg = (
        conn_or_db.backend == "postgres"
        if isinstance(conn_or_db, DBConnection)
        else bool(conn_or_db.is_postgres)
    )
    return "TRUE" if is_pg else "1"


def _false_literal(conn_or_db: Any) -> str:
    is_pg = (
        conn_or_db.backend == "postgres"
        if isinstance(conn_or_db, DBConnection)
        else bool(conn_or_db.is_postgres)
    )
    return "FALSE" if is_pg else "0"


def _bool_param(conn: DBConnection, value: bool) -> Any:
    return bool(value) if conn.backend == "postgres" else (1 if value else 0)


def _now_expr(conn: DBConnection) -> str:
    return "NOW()" if conn.backend == "postgres" else "datetime('now')"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            return loaded if isinstance(loaded, dict) else {}
        except ValueError:
            return {}
    return {}


def _notify_live_graph_safe(
    payload: dict[str, Any],
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]] = None,
) -> None:
    if live_graph_hook is None:
        return
    try:
        live_graph_hook(payload)
    except Exception as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "admin_live_graph_hook_error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                default=str,
            )
        )


def _invalidate_caches(cache: Optional[CacheService]) -> None:
    if cache is not None:
        cache.invalidate_competition_caches()


def _invalidate_catalog_caches(cache: Optional[CacheService]) -> None:
    if cache is None:
        return
    if hasattr(cache, "invalidate_catalog_caches"):
        cache.invalidate_catalog_caches()
    elif hasattr(cache, "delete"):
        cache.delete(PUBLIC_COLLEGES_CACHE_KEY)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _generate_custom_college_code(norm_name: str) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", norm_name.upper())[:6] or "CUST"
    return f"{prefix}-{secrets.token_hex(3).upper()}"


# ---------------------------------------------------------------------------
# 1. Dashboard, Leaderboard, Winner Determination & Volunteer Scan Counts
# ---------------------------------------------------------------------------
def get_volunteer_scan_counts(
    db_or_conn: Union[Database, DBConnection],
) -> list[VolunteerScanCountItem]:
    """Return total QR scans, valid scans, and submissions per volunteer."""
    sql = """
        SELECT
            u.id AS volunteer_id,
            u.full_name AS volunteer_name,
            COUNT(qse.id) AS total_scans,
            COUNT(CASE WHEN qse.token_status = 'valid' THEN 1 END) AS valid_scans,
            COUNT(CASE WHEN qse.outcome = 'submitted' THEN 1 END) AS submitted_count
        FROM users u
        LEFT JOIN qr_scan_events qse ON qse.volunteer_id = u.id
        WHERE u.role = 'volunteer'
        GROUP BY u.id, u.full_name
        ORDER BY total_scans DESC, u.full_name ASC
    """
    if isinstance(db_or_conn, DBConnection):
        rows = db_or_conn.fetchall(sql)
    else:
        with db_or_conn.connection() as conn:
            rows = conn.fetchall(sql)

    return [
        VolunteerScanCountItem(
            volunteer_id=int(r["volunteer_id"]),
            volunteer_name=str(r["volunteer_name"]),
            total_scans=int(r["total_scans"]),
            valid_scans=int(r["valid_scans"]),
            submitted_count=int(r["submitted_count"]),
        )
        for r in rows
    ]


def _query_college_leaderboard(conn: DBConnection) -> list[CollegeScoreItem]:
    valid_literal = _true_literal(conn)
    rows = conn.fetchall(
        f"""
        SELECT
            c.id AS college_id,
            c.name AS college_name,
            c.code AS college_code,
            c.cc_code AS cc_code,
            COALESCE(SUM(CASE WHEN p.is_valid = {valid_literal} THEN p.points ELSE 0 END), 0) AS total_points,
            COUNT(DISTINCT CASE WHEN p.is_valid = {valid_literal} THEN p.student_id END) AS total_participating_students,
            COUNT(CASE WHEN p.is_valid = {valid_literal} THEN p.id END) AS total_game_participations
        FROM colleges c
        LEFT JOIN users u ON u.college_id = c.id AND u.role = 'student'
        LEFT JOIN participations p ON p.student_id = u.id
        GROUP BY c.id, c.name, c.code, c.cc_code
        ORDER BY total_points DESC, total_game_participations DESC, c.name ASC
        """
    )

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
                college_name=str(row["college_name"]),
                college_code=str(row["college_code"]),
                cc_code=str(row["cc_code"]) if row.get("cc_code") else None,
                total_points=pts,
                total_participating_students=int(row["total_participating_students"]),
                total_game_participations=int(row["total_game_participations"]),
                rank=current_rank,
            )
        )
    return leaderboard


def get_college_leaderboard(
    db: Database,
    cache: Optional[CacheService] = None,
) -> tuple[list[CollegeScoreItem], bool]:
    """Compute competition-ranked college leaderboard (`1, 1, 3` ties)."""
    cache_key = "envision:admin:college_leaderboard"
    if cache is not None:
        cached_data = cache.get_json(cache_key)
        if cached_data is not None:
            return [CollegeScoreItem(**item) for item in cached_data], True

    with db.connection() as conn:
        leaderboard = _query_college_leaderboard(conn)

    if cache is not None:
        cache.set_json(cache_key, [item.model_dump() for item in leaderboard])
    return leaderboard, False


def get_winner_status(leaderboard: list[CollegeScoreItem]) -> WinnerDeterminationResponse:
    """Determine winner or tie status from competition-ranked college leaderboard."""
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


def get_dashboard_summary(
    db: Database,
    cache: Optional[CacheService] = None,
) -> AdminDashboardSummary:
    """Return KPIs, winner/tie status, college leaderboard, and volunteer scan counts."""
    lb_key = "envision:admin:college_leaderboard"
    stats_key = "envision:admin:event_stats"
    vol_scans_key = "envision:admin:volunteer_scan_counts"
    cached_lb = cache.get_json(lb_key) if cache is not None else None
    lb_cached = cached_lb is not None
    leaderboard = [CollegeScoreItem(**item) for item in cached_lb] if cached_lb is not None else None

    stats = cache.get_json(stats_key) if cache is not None else None
    stats_cached = stats is not None

    cached_vol_scans = None
    if cache is not None:
        try:
            cached_vol_scans = cache.get_json(vol_scans_key)
        except Exception:
            cached_vol_scans = None
    volunteer_scan_counts = (
        [VolunteerScanCountItem(**item) for item in cached_vol_scans]
        if isinstance(cached_vol_scans, list)
        else None
    )

    valid_literal = _true_literal(db)
    with db.connection() as conn:
        if leaderboard is None:
            leaderboard = _query_college_leaderboard(conn)
            if cache is not None:
                cache.set_json(lb_key, [item.model_dump() for item in leaderboard])
        if stats is None:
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
            assert row is not None
            stats = {
                "total_colleges": int(row["total_colleges"]),
                "total_students": int(row["total_students"]),
                "total_games": int(row["total_games"]),
                "total_participations": int(row["total_participations"]),
                "total_points": int(row["total_points"]),
            }
            if cache is not None:
                cache.set_json(stats_key, stats)
        if volunteer_scan_counts is None:
            volunteer_scan_counts = get_volunteer_scan_counts(conn)
            if cache is not None:
                try:
                    cache.set_json(
                        vol_scans_key,
                        [item.model_dump() for item in volunteer_scan_counts],
                        ttl_seconds=12,
                    )
                except Exception:
                    pass

    winner = get_winner_status(leaderboard)
    leading_colleges = (
        winner.tied_colleges
        if winner.is_tie
        else ([winner.winning_college] if winner.winning_college is not None else [])
    )

    return AdminDashboardSummary(
        total_participating_colleges=int(stats["total_colleges"]),
        total_registered_students=int(stats["total_students"]),
        total_games=int(stats["total_games"]),
        total_participation_records=int(stats["total_participations"]),
        total_points_distributed=int(stats["total_points"]),
        current_leading_colleges=leading_colleges,
        is_tie=winner.is_tie,
        winner_status=winner,
        college_leaderboard=leaderboard,
        volunteer_scan_counts=volunteer_scan_counts,
        cached=lb_cached and stats_cached,
    )


# ---------------------------------------------------------------------------
# 2. All The Details (`list_participations`) & Immutable Ledger (`adjust_participation`)
# ---------------------------------------------------------------------------
def _fetch_participation_detail_row(
    conn: DBConnection,
    participation_id: int,
) -> Optional[IndividualParticipationRecord]:
    row = conn.fetchone(
        """
        SELECT
            p.id AS participation_id,
            s.id AS student_id,
            s.full_name AS student_name,
            s.email AS student_email,
            COALESCE(c.name, s.custom_college_name, '') AS college_name,
            g.id AS game_id,
            g.name AS game_name,
            p.result,
            p.points,
            p.is_valid,
            v.full_name AS volunteer_name,
            COALESCE(sa_agg.adjustment_count, 0) AS adjustment_count,
            p.notes,
            p.created_at,
            p.updated_at
        FROM participations p
        JOIN users s ON s.id = p.student_id
        LEFT JOIN colleges c ON c.id = s.college_id
        JOIN games g ON g.id = p.game_id
        JOIN users v ON v.id = p.volunteer_id
        LEFT JOIN (
            SELECT participation_id, COUNT(*) AS adjustment_count
            FROM score_adjustments
            GROUP BY participation_id
        ) sa_agg ON sa_agg.participation_id = p.id
        WHERE p.id = ?
        """,
        (int(participation_id),),
    )
    if row is None:
        return None
    return IndividualParticipationRecord(
        participation_id=int(row["participation_id"]),
        student_id=int(row["student_id"]),
        student_name=str(row["student_name"]),
        student_email=str(row["student_email"]),
        college_name=str(row["college_name"]),
        game_id=int(row["game_id"]),
        game_name=str(row["game_name"]),
        result=str(row["result"]),  # type: ignore[arg-type]
        points=int(row["points"]),
        is_valid=bool(row["is_valid"]),
        volunteer_name=str(row["volunteer_name"]),
        adjustment_count=int(row["adjustment_count"]),
        notes=str(row["notes"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def list_participations(
    db: Database,
    *,
    page: int = 1,
    page_size: int = 50,
    college_id: Optional[int] = None,
    game_id: Optional[int] = None,
    status_filter: Optional[str] = None,
    search: Optional[str] = None,
) -> AdminIndividualRecordsResponse:
    """Return paginated, filterable `All The Details` participation records with adjustment counts."""
    clean_page = max(1, int(page))
    clean_page_size = max(1, min(200, int(page_size)))
    offset = (clean_page - 1) * clean_page_size

    where_clauses: list[str] = []
    params: list[Any] = []

    if college_id is not None:
        where_clauses.append("s.college_id = ?")
        params.append(int(college_id))

    if game_id is not None:
        where_clauses.append("p.game_id = ?")
        params.append(int(game_id))

    if status_filter is not None and status_filter.strip():
        norm_status = status_filter.strip().lower()
        if norm_status == "valid":
            where_clauses.append(f"p.is_valid = {_true_literal(db)}")
        elif norm_status == "reversed":
            where_clauses.append(f"p.is_valid = {_false_literal(db)}")
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_STATUS_FILTER",
                    "message": "status must be 'valid' or 'reversed'",
                },
            )

    if search is not None and search.strip():
        like_term = f"%{_escape_like(search.strip().lower())}%"
        where_clauses.append(
            "("
            "LOWER(s.full_name) LIKE ? ESCAPE '\\' "
            "OR LOWER(s.email) LIKE ? ESCAPE '\\' "
            "OR LOWER(COALESCE(c.name, s.custom_college_name, '')) LIKE ? ESCAPE '\\' "
            "OR LOWER(g.name) LIKE ? ESCAPE '\\' "
            "OR LOWER(v.full_name) LIKE ? ESCAPE '\\'"
            ")"
        )
        params.extend([like_term, like_term, like_term, like_term, like_term])

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    base_joins = """
        FROM participations p
        JOIN users s ON s.id = p.student_id
        LEFT JOIN colleges c ON c.id = s.college_id
        JOIN games g ON g.id = p.game_id
        JOIN users v ON v.id = p.volunteer_id
    """

    with db.connection() as conn:
        count_row = conn.fetchone(f"SELECT COUNT(*) AS total {base_joins} {where_sql}", tuple(params))
        total = int(count_row["total"]) if count_row is not None else 0

        rows = conn.fetchall(
            f"""
            SELECT
                p.id AS participation_id,
                s.id AS student_id,
                s.full_name AS student_name,
                s.email AS student_email,
                COALESCE(c.name, s.custom_college_name, '') AS college_name,
                g.id AS game_id,
                g.name AS game_name,
                p.result,
                p.points,
                p.is_valid,
                v.full_name AS volunteer_name,
                COALESCE(sa_agg.adjustment_count, 0) AS adjustment_count,
                p.notes,
                p.created_at,
                p.updated_at
            {base_joins}
            LEFT JOIN (
                SELECT participation_id, COUNT(*) AS adjustment_count
                FROM score_adjustments
                GROUP BY participation_id
            ) sa_agg ON sa_agg.participation_id = p.id
            {where_sql}
            ORDER BY p.created_at DESC, p.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, clean_page_size, offset),
        )

    items = [
        IndividualParticipationRecord(
            participation_id=int(r["participation_id"]),
            student_id=int(r["student_id"]),
            student_name=str(r["student_name"]),
            student_email=str(r["student_email"]),
            college_name=str(r["college_name"]),
            game_id=int(r["game_id"]),
            game_name=str(r["game_name"]),
            result=str(r["result"]),  # type: ignore[arg-type]
            points=int(r["points"]),
            is_valid=bool(r["is_valid"]),
            volunteer_name=str(r["volunteer_name"]),
            adjustment_count=int(r["adjustment_count"]),
            notes=str(r["notes"]),
            created_at=str(r["created_at"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    ]
    return AdminIndividualRecordsResponse(
        items=items,
        records=items,
        total=total,
        page=clean_page,
        page_size=clean_page_size,
    )


def _apply_participation_adjustment_in_tx(
    conn: DBConnection,
    *,
    admin_id: int,
    participation_id: int,
    existing: dict[str, Any],
    clean_action: str,
    clean_reason: str,
    result: Optional[str] = None,
    notes: Optional[str] = None,
    request_id: str = "",
    ip_hash: str = "",
    allow_result_on_reverse: bool = False,
) -> tuple[IndividualParticipationRecord, dict[str, Any]]:
    game = conn.fetchone(
        "SELECT id, winner_points, participant_points FROM games WHERE id = ?",
        (int(existing["game_id"]),),
    )
    winner_pts = int(game["winner_points"]) if game is not None else DEFAULT_POINTS_BY_RESULT["winner"]
    part_pts = int(game["participant_points"]) if game is not None else DEFAULT_POINTS_BY_RESULT["participant"]

    prev_result = str(existing["result"])
    prev_points = int(existing["points"])
    prev_valid = bool(existing["is_valid"])
    new_notes = str(existing["notes"]) if notes is None else notes.strip()

    new_result = prev_result
    new_points = prev_points
    new_valid = prev_valid
    set_voided_fields = False
    clear_voided_fields = False

    if clean_action == "VERIFY":
        new_result = prev_result
        new_points = prev_points
        new_valid = prev_valid
    elif clean_action == "CORRECT_SCORE":
        if not prev_valid:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "CANNOT_CORRECT_VOIDED",
                    "message": "Cannot correct score of a voided participation record",
                },
            )
        assert result is not None
        new_result = result
        new_points = winner_pts if new_result == "winner" else part_pts
        new_valid = prev_valid
    elif clean_action == "REVERSE":
        if not prev_valid and not (allow_result_on_reverse and (result is not None or notes is not None)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "ALREADY_VOIDED",
                    "message": "Participation record is already reversed/voided",
                },
            )
        if allow_result_on_reverse and result is not None:
            new_result = result
            new_points = winner_pts if new_result == "winner" else part_pts
        else:
            new_result = prev_result
            new_points = prev_points
        new_valid = False
        set_voided_fields = True
    elif clean_action == "RESTORE":
        if prev_valid:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "ALREADY_ACTIVE",
                    "message": "Participation record is already active",
                },
            )
        new_result = result if result is not None else prev_result
        new_points = (
            (winner_pts if new_result == "winner" else part_pts)
            if result is not None
            else prev_points
        )
        new_valid = True
        clear_voided_fields = True

    now_expr = _now_expr(conn)
    valid_param = _bool_param(conn, new_valid)

    if set_voided_fields:
        conn.execute(
            f"""
            UPDATE participations
            SET result = ?, points = ?, is_valid = ?, notes = ?,
                voided_at = {now_expr}, voided_by = ?, updated_at = {now_expr}
            WHERE id = ?
            """,
            (new_result, new_points, valid_param, new_notes, int(admin_id), int(participation_id)),
        )
    elif clear_voided_fields:
        conn.execute(
            f"""
            UPDATE participations
            SET result = ?, points = ?, is_valid = ?, notes = ?,
                voided_at = NULL, voided_by = NULL, updated_at = {now_expr}
            WHERE id = ?
            """,
            (new_result, new_points, valid_param, new_notes, int(participation_id)),
        )
    else:
        conn.execute(
            f"""
            UPDATE participations
            SET result = ?, points = ?, is_valid = ?, notes = ?, updated_at = {now_expr}
            WHERE id = ?
            """,
            (new_result, new_points, valid_param, new_notes, int(participation_id)),
        )

    adjustment_id = conn.insert_and_get_id(
        """
        INSERT INTO score_adjustments (
            participation_id, actor_id, action_type,
            prev_result, new_result, prev_points, new_points,
            prev_valid, new_valid, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(participation_id),
            int(admin_id),
            clean_action,
            prev_result,
            new_result,
            prev_points,
            new_points,
            _bool_param(conn, prev_valid),
            _bool_param(conn, new_valid),
            clean_reason,
        ),
    )

    audit_details = {
        "adjustment_id": adjustment_id,
        "action_type": clean_action,
        "prev_result": prev_result,
        "new_result": new_result,
        "prev_points": prev_points,
        "new_points": new_points,
        "prev_valid": prev_valid,
        "new_valid": new_valid,
        "reason": clean_reason,
    }
    record_audit_event(
        conn,
        request_id=request_id,
        actor_id=int(admin_id),
        actor_role="admin",
        action=f"PARTICIPATION_{clean_action}",
        entity_type="participation",
        entity_id=str(participation_id),
        outcome="success",
        reason_code=clean_action,
        ip_hash=ip_hash,
        details=audit_details,
    )

    updated_record = _fetch_participation_detail_row(conn, participation_id)
    assert updated_record is not None
    audit_payload = {
        "event": "participation_adjusted",
        "request_id": request_id,
        "participation_id": int(participation_id),
        "action": clean_action,
        "new_points": new_points,
        "new_valid": new_valid,
    }
    return updated_record, audit_payload


def adjust_participation(
    db: Database,
    cache: Optional[CacheService],
    admin_id: int,
    participation_id: int,
    *,
    action: str,
    reason: str,
    result: Optional[str] = None,
    notes: Optional[str] = None,
    request_id: str = "",
    ip_hash: str = "",
    idempotency_key: Optional[str] = None,
    endpoint: str = "/api/admin/participations/adjust",
    idempotency_service: Optional[IdempotencyService] = None,
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]] = None,
) -> IndividualParticipationRecord:
    """Lock participation row, apply adjustment, write score_adjustments + audit_logs atomically."""
    clean_action = str(action or "").strip().upper()
    if clean_action not in {"VERIFY", "CORRECT_SCORE", "REVERSE", "RESTORE"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_ADJUSTMENT_ACTION",
                "message": "action must be VERIFY, CORRECT_SCORE, REVERSE, or RESTORE",
            },
        )

    clean_reason = (reason or "").strip()
    if len(clean_reason) < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "REASON_REQUIRED",
                "message": "Adjustment reason (minimum 3 characters) is required",
            },
        )

    if clean_action == "CORRECT_SCORE" and result not in DEFAULT_POINTS_BY_RESULT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "RESULT_REQUIRED",
                "message": "result ('winner' or 'participant') is required for CORRECT_SCORE",
            },
        )
    if result is not None and result not in DEFAULT_POINTS_BY_RESULT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_RESULT", "message": "Invalid result value"},
        )

    clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    idem_svc = idempotency_service or _DEFAULT_IDEMPOTENCY_SERVICE
    actor_key = f"admin:{int(admin_id)}"
    payload_hash = (
        idem_svc.compute_payload_hash(
            {
                "participation_id": int(participation_id),
                "action": clean_action,
                "result": result,
                "reason": clean_reason,
                "notes": notes.strip() if notes is not None else None,
            }
        )
        if clean_idem is not None
        else ""
    )

    updated_record: Optional[IndividualParticipationRecord] = None
    was_replay = False
    audit_payload: dict[str, Any] = {}

    try:
        with db.transaction() as conn:
            if clean_idem is not None:
                replay = idem_svc.check(
                    conn,
                    actor_key=actor_key,
                    endpoint=endpoint,
                    key=clean_idem,
                    payload_hash=payload_hash,
                )
                if replay is not None:
                    updated_record = IndividualParticipationRecord(**replay.response_body)
                    was_replay = True

            if not was_replay:
                existing = conn.fetchone_for_update(
                    "SELECT * FROM participations WHERE id = ?",
                    (int(participation_id),),
                )
                if existing is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail={
                            "code": "PARTICIPATION_NOT_FOUND",
                            "message": "Participation record not found",
                        },
                    )

                updated_record, audit_payload = _apply_participation_adjustment_in_tx(
                    conn,
                    admin_id=admin_id,
                    participation_id=participation_id,
                    existing=existing,
                    clean_action=clean_action,
                    clean_reason=clean_reason,
                    result=result,
                    notes=notes,
                    request_id=request_id,
                    ip_hash=ip_hash,
                )

                if clean_idem is not None:
                    raced = idem_svc.save(
                        conn,
                        actor_key=actor_key,
                        endpoint=endpoint,
                        key=clean_idem,
                        payload_hash=payload_hash,
                        status_code=200,
                        response_body=updated_record.model_dump(),
                    )
                    if raced is not None:
                        updated_record = IndividualParticipationRecord(**raced.response_body)
                        was_replay = True
    except DuplicateRecordError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ACTIVE_PARTICIPATION_EXISTS",
                "message": "Cannot restore participation: student already has an active record for this game",
            },
        ) from exc

    assert updated_record is not None
    if not was_replay:
        _invalidate_caches(cache)
        _notify_live_graph_safe(audit_payload, live_graph_hook=live_graph_hook)

    return updated_record


def correct_participation(
    db: Database,
    cache: Optional[CacheService],
    admin_id: int,
    participation_id: int,
    *,
    is_valid: Optional[bool] = None,
    result: Optional[str] = None,
    notes: Optional[str] = None,
    reason: Optional[str] = None,
    request_id: str = "",
    ip_hash: str = "",
    idempotency_key: Optional[str] = None,
    endpoint: str = "/api/admin/participations/patch",
    idempotency_service: Optional[IdempotencyService] = None,
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]] = None,
) -> IndividualParticipationRecord:
    """Single-transaction wrapper mapping PATCH payload onto participation adjustments."""
    if result is not None and result not in DEFAULT_POINTS_BY_RESULT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_RESULT", "message": "Invalid result value"},
        )

    clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    idem_svc = idempotency_service or _DEFAULT_IDEMPOTENCY_SERVICE
    actor_key = f"admin:{int(admin_id)}"
    effective_reason = (reason or "").strip() or (notes or "").strip() or "Admin participation adjustment"
    if len(effective_reason) < 3:
        effective_reason = "Admin participation adjustment"

    payload_hash = (
        idem_svc.compute_payload_hash(
            {
                "participation_id": int(participation_id),
                "is_valid": is_valid,
                "result": result,
                "notes": notes.strip() if notes is not None else None,
                "reason": effective_reason,
            }
        )
        if clean_idem is not None
        else ""
    )

    updated_record: Optional[IndividualParticipationRecord] = None
    was_replay = False
    audit_payload: dict[str, Any] = {}

    try:
        with db.transaction() as conn:
            if clean_idem is not None:
                replay = idem_svc.check(
                    conn,
                    actor_key=actor_key,
                    endpoint=endpoint,
                    key=clean_idem,
                    payload_hash=payload_hash,
                )
                if replay is not None:
                    updated_record = IndividualParticipationRecord(**replay.response_body)
                    was_replay = True

            if not was_replay:
                existing = conn.fetchone_for_update(
                    "SELECT * FROM participations WHERE id = ?",
                    (int(participation_id),),
                )
                if existing is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail={
                            "code": "PARTICIPATION_NOT_FOUND",
                            "message": "Participation record not found",
                        },
                    )

                currently_valid = bool(existing["is_valid"])
                if is_valid is False:
                    action = "REVERSE"
                elif is_valid is True:
                    action = (
                        "RESTORE"
                        if not currently_valid
                        else ("CORRECT_SCORE" if result is not None else "VERIFY")
                    )
                elif result is not None:
                    action = "CORRECT_SCORE"
                else:
                    action = "VERIFY"

                if not (reason or "").strip() and not (notes or "").strip():
                    effective_reason = f"Admin {action.lower()} update"

                updated_record, audit_payload = _apply_participation_adjustment_in_tx(
                    conn,
                    admin_id=admin_id,
                    participation_id=participation_id,
                    existing=existing,
                    clean_action=action,
                    clean_reason=effective_reason,
                    result=result,
                    notes=notes,
                    request_id=request_id,
                    ip_hash=ip_hash,
                    allow_result_on_reverse=True,
                )

                if clean_idem is not None:
                    raced = idem_svc.save(
                        conn,
                        actor_key=actor_key,
                        endpoint=endpoint,
                        key=clean_idem,
                        payload_hash=payload_hash,
                        status_code=200,
                        response_body=updated_record.model_dump(),
                    )
                    if raced is not None:
                        updated_record = IndividualParticipationRecord(**raced.response_body)
                        was_replay = True
    except DuplicateRecordError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ACTIVE_PARTICIPATION_EXISTS",
                "message": "Cannot restore participation: student already has an active record for this game",
            },
        ) from exc

    assert updated_record is not None
    if not was_replay:
        _invalidate_caches(cache)
        _notify_live_graph_safe(audit_payload, live_graph_hook=live_graph_hook)

    return updated_record


# ---------------------------------------------------------------------------
# 3. Colleges ("Other" Custom College Approval/Merge) & CC Codes
# ---------------------------------------------------------------------------
def list_colleges(db: Database) -> list[AdminCollegeItem]:
    """Return all canonical and custom colleges ordered by name."""
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT id, name, code, cc_code, is_custom, approved, created_at
            FROM colleges
            ORDER BY is_custom ASC, name ASC
            """
        )
    return [
        AdminCollegeItem(
            id=int(r["id"]),
            name=str(r["name"]),
            code=str(r["code"]),
            cc_code=str(r["cc_code"]) if r.get("cc_code") else None,
            is_custom=bool(r["is_custom"]),
            approved=bool(r["approved"]),
            created_at=str(r["created_at"]),
        )
        for r in rows
    ]


def _merge_colleges_in_tx(
    conn: DBConnection,
    admin: AuthenticatedUser,
    *,
    source_college_id: int,
    target_college_id: int,
    request_id: str,
    ip_hash: str,
) -> AdminCollegeMergeResult:
    if int(source_college_id) == int(target_college_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_COLLEGE_MERGE",
                "message": "Source and target colleges must be different",
            },
        )

    source = conn.fetchone_for_update(
        "SELECT id, name, code, cc_code, is_custom, approved FROM colleges WHERE id = ?",
        (int(source_college_id),),
    )
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "COLLEGE_NOT_FOUND", "message": "Source college not found"},
        )

    target = conn.fetchone_for_update(
        "SELECT id, name, code, cc_code, is_custom, approved FROM colleges WHERE id = ?",
        (int(target_college_id),),
    )
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "TARGET_COLLEGE_NOT_FOUND", "message": "Target college not found"},
        )

    now_expr = _now_expr(conn)
    cur = conn.execute(
        f"""
        UPDATE users
        SET college_id = ?, custom_college_name = NULL, updated_at = {now_expr}
        WHERE college_id = ?
        """,
        (int(target_college_id), int(source_college_id)),
    )
    reassigned = max(0, int(getattr(cur, "rowcount", 0) or 0))
    conn.execute("DELETE FROM colleges WHERE id = ?", (int(source_college_id),))

    record_audit_event(
        conn,
        request_id=request_id,
        actor_id=admin.id,
        actor_role=admin.role,
        action="COLLEGE_MERGED",
        entity_type="college",
        entity_id=str(target_college_id),
        outcome="success",
        ip_hash=ip_hash,
        details={
            "source_college_id": int(source_college_id),
            "source_college_name": str(source["name"]),
            "target_college_id": int(target_college_id),
            "target_college_name": str(target["name"]),
            "reassigned_students": reassigned,
        },
    )

    return AdminCollegeMergeResult(
        merged=True,
        source_college_id=int(source_college_id),
        source_college_name=str(source["name"]),
        target_college_id=int(target_college_id),
        target_college_name=str(target["name"]),
        reassigned_students=reassigned,
    )


def create_or_update_college(
    db: Database,
    cache: Optional[CacheService],
    admin: AuthenticatedUser,
    *,
    college_id: Optional[int] = None,
    name: Optional[str] = None,
    code: Optional[str] = None,
    cc_code: Optional[str] = None,
    approved: Optional[bool] = None,
    merge_into_college_id: Optional[int] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> Union[AdminCollegeItem, AdminCollegeMergeResult]:
    """Create, update/approve, or merge a custom ('Other') college into a canonical college."""
    if college_id is not None and merge_into_college_id is not None:
        with db.transaction() as conn:
            merged = _merge_colleges_in_tx(
                conn,
                admin,
                source_college_id=college_id,
                target_college_id=merge_into_college_id,
                request_id=request_id,
                ip_hash=ip_hash,
            )
        _invalidate_caches(cache)
        _invalidate_catalog_caches(cache)
        return merged

    clean_cc = cc_code.strip().upper() if cc_code is not None and cc_code.strip() else None

    if college_id is None:
        if not name or len(name.strip()) < 2:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_COLLEGE_NAME", "message": "College name is required"},
            )
        if not code or not _CODE_RE.match(code.strip().upper()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_COLLEGE_CODE",
                    "message": "College code must be 2-64 alphanumeric, underscore, or hyphen characters",
                },
            )
        clean_name = " ".join(name.split())
        clean_code = code.strip().upper()
        is_approved = True if approved is None else bool(approved)

        try:
            with db.transaction() as conn:
                new_id = conn.insert_and_get_id(
                    """
                    INSERT INTO colleges (name, code, cc_code, is_custom, approved)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        clean_name,
                        clean_code,
                        clean_cc,
                        _bool_param(conn, False),
                        _bool_param(conn, is_approved),
                    ),
                )
                record_audit_event(
                    conn,
                    request_id=request_id,
                    actor_id=admin.id,
                    actor_role=admin.role,
                    action="COLLEGE_CREATED",
                    entity_type="college",
                    entity_id=str(new_id),
                    outcome="success",
                    ip_hash=ip_hash,
                    details={"name": clean_name, "code": clean_code, "cc_code": clean_cc},
                )
                row = conn.fetchone(
                    "SELECT id, name, code, cc_code, is_custom, approved, created_at FROM colleges WHERE id = ?",
                    (new_id,),
                )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "DUPLICATE_COLLEGE",
                    "message": "A college with that name or code already exists",
                },
            ) from exc

        _invalidate_caches(cache)
        _invalidate_catalog_caches(cache)
        assert row is not None
        return AdminCollegeItem(
            id=int(row["id"]),
            name=str(row["name"]),
            code=str(row["code"]),
            cc_code=str(row["cc_code"]) if row.get("cc_code") else None,
            is_custom=bool(row["is_custom"]),
            approved=bool(row["approved"]),
            created_at=str(row["created_at"]),
        )

    try:
        with db.transaction() as conn:
            existing = conn.fetchone_for_update(
                "SELECT id, name, code, cc_code, is_custom, approved, created_at FROM colleges WHERE id = ?",
                (int(college_id),),
            )
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "COLLEGE_NOT_FOUND", "message": "College not found"},
                )

            new_name = " ".join(name.split()) if name is not None else str(existing["name"])
            if len(new_name) < 2:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"code": "INVALID_COLLEGE_NAME", "message": "College name is too short"},
                )
            new_code = code.strip().upper() if code is not None else str(existing["code"])
            if not _CODE_RE.match(new_code):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_COLLEGE_CODE",
                        "message": "College code must be 2-64 alphanumeric, underscore, or hyphen characters",
                    },
                )
            new_cc = clean_cc if cc_code is not None else (str(existing["cc_code"]) if existing.get("cc_code") else None)
            new_approved = bool(approved) if approved is not None else bool(existing["approved"])
            new_is_custom = False if approved is True else bool(existing["is_custom"])

            conn.execute(
                """
                UPDATE colleges
                SET name = ?, code = ?, cc_code = ?, is_custom = ?, approved = ?
                WHERE id = ?
                """,
                (
                    new_name,
                    new_code,
                    new_cc,
                    _bool_param(conn, new_is_custom),
                    _bool_param(conn, new_approved),
                    int(college_id),
                ),
            )
            record_audit_event(
                conn,
                request_id=request_id,
                actor_id=admin.id,
                actor_role=admin.role,
                action="COLLEGE_UPDATED",
                entity_type="college",
                entity_id=str(college_id),
                outcome="success",
                ip_hash=ip_hash,
                details={
                    "name": new_name,
                    "code": new_code,
                    "cc_code": new_cc,
                    "approved": new_approved,
                    "is_custom": new_is_custom,
                },
            )
            row = conn.fetchone(
                "SELECT id, name, code, cc_code, is_custom, approved, created_at FROM colleges WHERE id = ?",
                (int(college_id),),
            )
    except DuplicateRecordError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_COLLEGE",
                "message": "A college with that name or code already exists",
            },
        ) from exc

    _invalidate_caches(cache)
    _invalidate_catalog_caches(cache)
    assert row is not None
    return AdminCollegeItem(
        id=int(row["id"]),
        name=str(row["name"]),
        code=str(row["code"]),
        cc_code=str(row["cc_code"]) if row.get("cc_code") else None,
        is_custom=bool(row["is_custom"]),
        approved=bool(row["approved"]),
        created_at=str(row["created_at"]),
    )


def list_cc_codes(db: Database) -> list[CCCodeOption]:
    """List all admin-managed CC codes."""
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT id, code, college_name, is_active
            FROM cc_codes
            ORDER BY code ASC
            """
        )
    return [
        CCCodeOption(
            id=int(r["id"]),
            code=str(r["code"]),
            college_name=str(r["college_name"]),
            is_active=bool(r["is_active"]),
        )
        for r in rows
    ]


def create_or_toggle_cc_code(
    db: Database,
    admin: AuthenticatedUser,
    *,
    cc_id: Optional[int] = None,
    code: Optional[str] = None,
    college_name: Optional[str] = None,
    is_active: Optional[bool] = None,
    request_id: str = "",
    ip_hash: str = "",
    cache: Optional[CacheService] = None,
) -> CCCodeOption:
    """Exclusively create or update/toggle an Admin-controlled CC code."""
    if cc_id is None:
        clean_code = (code or "").strip().upper()
        if not _CODE_RE.match(clean_code):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_CC_CODE",
                    "message": "CC code must be 2-64 alphanumeric, underscore, or hyphen characters",
                },
            )
        clean_college = (college_name or "").strip()
        active_flag = True if is_active is None else bool(is_active)

        try:
            with db.transaction() as conn:
                new_id = conn.insert_and_get_id(
                    """
                    INSERT INTO cc_codes (code, college_name, is_active, created_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (clean_code, clean_college, _bool_param(conn, active_flag), admin.id),
                )
                record_audit_event(
                    conn,
                    request_id=request_id,
                    actor_id=admin.id,
                    actor_role=admin.role,
                    action="CC_CODE_CREATED",
                    entity_type="cc_code",
                    entity_id=str(new_id),
                    outcome="success",
                    ip_hash=ip_hash,
                    details={"code": clean_code, "college_name": clean_college, "is_active": active_flag},
                )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "DUPLICATE_CC_CODE", "message": "CC code already exists"},
            ) from exc

        _invalidate_catalog_caches(cache)
        return CCCodeOption(
            id=new_id,
            code=clean_code,
            college_name=clean_college,
            is_active=active_flag,
        )

    with db.transaction() as conn:
        existing = conn.fetchone_for_update(
            "SELECT id, code, college_name, is_active FROM cc_codes WHERE id = ?",
            (int(cc_id),),
        )
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "CC_CODE_NOT_FOUND", "message": "CC code not found"},
            )

        new_college = college_name.strip() if college_name is not None else str(existing["college_name"])
        if is_active is None and college_name is None:
            new_active = not bool(existing["is_active"])
        elif is_active is not None:
            new_active = bool(is_active)
        else:
            new_active = bool(existing["is_active"])

        conn.execute(
            "UPDATE cc_codes SET college_name = ?, is_active = ? WHERE id = ?",
            (new_college, _bool_param(conn, new_active), int(cc_id)),
        )
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="CC_CODE_UPDATED",
            entity_type="cc_code",
            entity_id=str(cc_id),
            outcome="success",
            ip_hash=ip_hash,
            details={
                "code": str(existing["code"]),
                "college_name": new_college,
                "previous_active": bool(existing["is_active"]),
                "is_active": new_active,
            },
        )
        result = CCCodeOption(
            id=int(existing["id"]),
            code=str(existing["code"]),
            college_name=new_college,
            is_active=new_active,
        )

    _invalidate_catalog_caches(cache)
    return result


# ---------------------------------------------------------------------------
# 4. User Directory, Provisioning, Editing & Bulk CSV Import
# ---------------------------------------------------------------------------
def _fetch_user_directory_item(
    conn: DBConnection,
    user_id: int,
) -> Optional[AdminUserDirectoryItem]:
    row = conn.fetchone(
        """
        SELECT
            u.id, u.email, u.full_name, u.phone AS phone, u.role, u.college_id,
            COALESCE(c.name, u.custom_college_name) AS college_name,
            COALESCE(c.cc_code, u.custom_cc_name) AS cc_code,
            u.static_qr_code, u.is_active, u.created_at
        FROM users u
        LEFT JOIN colleges c ON c.id = u.college_id
        WHERE u.id = ?
        """,
        (int(user_id),),
    )
    if row is None:
        return None

    assigned_rows = conn.fetchall(
        """
        SELECT g.id AS game_id, g.name AS game_name
        FROM volunteer_game_assignments vga
        JOIN games g ON g.id = vga.game_id
        WHERE vga.volunteer_id = ?
        ORDER BY g.name ASC
        """,
        (int(user_id),),
    )
    return AdminUserDirectoryItem(
        id=int(row["id"]),
        email=str(row["email"]),
        full_name=str(row["full_name"]),
        phone=str(row["phone"]) if row.get("phone") else None,
        role=str(row["role"]),  # type: ignore[arg-type]
        college_id=int(row["college_id"]) if row.get("college_id") is not None else None,
        college_name=str(row["college_name"]) if row.get("college_name") else None,
        cc_code=str(row["cc_code"]) if row.get("cc_code") else None,
        static_qr_code=str(row["static_qr_code"]) if row.get("static_qr_code") else None,
        assigned_game_ids=[int(g["game_id"]) for g in assigned_rows],
        assigned_game_names=[str(g["game_name"]) for g in assigned_rows],
        is_active=bool(row["is_active"]),
        created_at=str(row["created_at"]),
    )


def list_users(
    db: Database,
    *,
    role: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> AdminUsersListResponse:
    """List student, volunteer, and admin accounts with pagination, college, and game assignments."""
    clean_limit = max(1, min(500, int(limit)))
    clean_offset = max(0, int(offset))
    where_clauses: list[str] = []
    params: list[Any] = []

    if role is not None and role.strip():
        clean_role = role.strip().lower()
        if clean_role not in {"student", "volunteer", "admin"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_ROLE", "message": "role must be student, volunteer, or admin"},
            )
        where_clauses.append("u.role = ?")
        params.append(clean_role)

    if search is not None and search.strip():
        like = f"%{_escape_like(search.strip().lower())}%"
        where_clauses.append("(LOWER(u.full_name) LIKE ? ESCAPE '\\' OR LOWER(u.email) LIKE ? ESCAPE '\\')")
        params.extend([like, like])

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    with db.connection() as conn:
        count_row = conn.fetchone(
            f"SELECT COUNT(*) AS total FROM users u {where_sql}",
            tuple(params),
        )
        total = int(count_row["total"]) if count_row is not None else 0

        user_rows = conn.fetchall(
            f"""
            SELECT
                u.id, u.email, u.full_name, u.phone AS phone, u.role, u.college_id,
                COALESCE(c.name, u.custom_college_name) AS college_name,
                COALESCE(c.cc_code, u.custom_cc_name) AS cc_code,
                u.static_qr_code, u.is_active, u.created_at
            FROM users u
            LEFT JOIN colleges c ON c.id = u.college_id
            {where_sql}
            ORDER BY u.id ASC
            LIMIT ? OFFSET ?
            """,
            (*params, clean_limit, clean_offset),
        )
        volunteer_ids = [int(r["id"]) for r in user_rows if str(r["role"]) == "volunteer"]
        if volunteer_ids:
            ph = ", ".join(["?"] * len(volunteer_ids))
            assign_rows = conn.fetchall(
                f"""
                SELECT vga.volunteer_id, g.id AS game_id, g.name AS game_name
                FROM volunteer_game_assignments vga
                JOIN games g ON g.id = vga.game_id
                WHERE vga.volunteer_id IN ({ph})
                ORDER BY g.name ASC
                """,
                tuple(volunteer_ids),
            )
        else:
            assign_rows = []

    games_by_vol: dict[int, tuple[list[int], list[str]]] = {}
    for ar in assign_rows:
        vid = int(ar["volunteer_id"])
        ids_list, names_list = games_by_vol.setdefault(vid, ([], []))
        ids_list.append(int(ar["game_id"]))
        names_list.append(str(ar["game_name"]))

    items: list[AdminUserDirectoryItem] = []
    for r in user_rows:
        uid = int(r["id"])
        g_ids, g_names = games_by_vol.get(uid, ([], []))
        items.append(
            AdminUserDirectoryItem(
                id=uid,
                email=str(r["email"]),
                full_name=str(r["full_name"]),
                phone=str(r["phone"]) if r.get("phone") else None,
                role=str(r["role"]),  # type: ignore[arg-type]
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
    return AdminUsersListResponse(users=items, total=total)


def _resolve_admin_student_college(
    conn: DBConnection,
    *,
    college_id: Optional[int],
    custom_college_name: Optional[str],
    cc_code: Optional[str],
    custom_cc_name: Optional[str],
) -> tuple[int, str, str, Optional[str], Optional[str]]:
    clean_cc = cc_code.strip().upper() if cc_code and cc_code.strip() else None
    clean_custom_cc = custom_cc_name.strip() if custom_cc_name and custom_cc_name.strip() else None

    if college_id is not None:
        college = conn.fetchone(
            "SELECT id, name, code, cc_code FROM colleges WHERE id = ?",
            (int(college_id),),
        )
        if college is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "COLLEGE_NOT_FOUND", "message": "College not found"},
            )
        return (
            int(college["id"]),
            str(college["name"]),
            str(college["code"]),
            None,
            clean_custom_cc or clean_cc,
        )

    if not custom_college_name or len(custom_college_name.strip()) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "COLLEGE_REQUIRED",
                "message": "college_id or custom_college_name is required for students",
            },
        )
    norm_college = " ".join(custom_college_name.split())
    existing = conn.fetchone(
        "SELECT id, name, code FROM colleges WHERE LOWER(TRIM(name)) = LOWER(?)",
        (norm_college,),
    )
    if existing is not None:
        return (
            int(existing["id"]),
            str(existing["name"]),
            str(existing["code"]),
            norm_college,
            clean_custom_cc or clean_cc,
        )

    gen_code = _generate_custom_college_code(norm_college)
    stored_cc = clean_cc or clean_custom_cc
    new_cid = conn.insert_and_get_id(
        """
        INSERT INTO colleges (name, code, cc_code, is_custom, approved)
        VALUES (?, ?, ?, ?, ?)
        """,
        (norm_college, gen_code, stored_cc, _bool_param(conn, True), _bool_param(conn, True)),
    )
    return (new_cid, norm_college, gen_code, norm_college, clean_custom_cc or clean_cc)


def _validate_game_ids(conn: DBConnection, game_ids: list[int]) -> list[int]:
    deduped = list(dict.fromkeys(int(gid) for gid in game_ids))
    if not deduped:
        return []
    placeholders = ", ".join(["?"] * len(deduped))
    rows = conn.fetchall(
        f"SELECT id FROM games WHERE id IN ({placeholders})",
        tuple(deduped),
    )
    found = {int(r["id"]) for r in rows}
    for gid in deduped:
        if gid not in found:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "GAME_NOT_FOUND", "message": f"Game {gid} not found"},
            )
    return deduped


def create_user(
    db: Database,
    cache: Optional[CacheService],
    admin: AuthenticatedUser,
    payload: AdminCreateUserRequest,
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
    idempotency_key: Optional[str] = None,
    endpoint: str = "/api/admin/users",
    idempotency_service: Optional[IdempotencyService] = None,
) -> AdminCreateUserResponse:
    """Provision a student or volunteer account and write `USER_PROVISIONED` audit log."""
    email = validate_college_email(payload.email, settings=settings, block_personal_emails=False)
    pw_hash = hash_password(payload.password)
    full_name = payload.full_name.strip()
    clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    idem_svc = idempotency_service or _DEFAULT_IDEMPOTENCY_SERVICE
    actor_key = f"admin:{int(admin.id)}"
    payload_hash = (
        idem_svc.compute_payload_hash(
            {
                "email": email,
                "full_name": full_name,
                "role": payload.role,
                "college_id": payload.college_id,
                "custom_college_name": payload.custom_college_name,
                "cc_code": payload.cc_code,
                "custom_cc_name": payload.custom_cc_name,
                "game_ids": list(payload.game_ids) if payload.game_ids else [],
            }
        )
        if clean_idem is not None
        else ""
    )

    was_replay = False
    response_obj: Optional[AdminCreateUserResponse] = None

    with db.transaction() as conn:
        if clean_idem is not None:
            replay = idem_svc.check(
                conn,
                actor_key=actor_key,
                endpoint=endpoint,
                key=clean_idem,
                payload_hash=payload_hash,
            )
            if replay is not None:
                return AdminCreateUserResponse(**replay.response_body)
        college_id: Optional[int] = None
        college_name: Optional[str] = None
        custom_college_name: Optional[str] = None
        custom_cc_name: Optional[str] = None
        qr_secret = generate_qr_secret()

        if payload.role == "student":
            (
                college_id,
                college_name,
                college_code,
                custom_college_name,
                custom_cc_name,
            ) = _resolve_admin_student_college(
                conn,
                college_id=payload.college_id,
                custom_college_name=payload.custom_college_name,
                cc_code=payload.cc_code,
                custom_cc_name=payload.custom_cc_name,
            )
            static_qr_code = generate_static_qr_code(college_code)
        else:
            static_qr_code = generate_static_qr_code("VOL")

        assigned_ids: list[int] = (
            _validate_game_ids(conn, list(payload.game_ids))
            if payload.role == "volunteer" and payload.game_ids
            else []
        )

        try:
            user_id = conn.insert_and_get_id(
                """
                INSERT INTO users (
                    email, full_name, password_hash, role, college_id,
                    custom_college_name, custom_cc_name, qr_secret, static_qr_code, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email,
                    full_name,
                    pw_hash,
                    payload.role,
                    college_id,
                    custom_college_name,
                    custom_cc_name,
                    qr_secret,
                    static_qr_code,
                    _bool_param(conn, True),
                ),
            )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "EMAIL_ALREADY_EXISTS", "message": "Email is already registered"},
            ) from exc

        if assigned_ids:
            conn.executemany(
                "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
                [(user_id, gid) for gid in assigned_ids],
            )

        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="USER_PROVISIONED",
            entity_type="user",
            entity_id=str(user_id),
            outcome="success",
            ip_hash=ip_hash,
            details={
                "role": payload.role,
                "email": email,
                "full_name": full_name,
                "college_id": college_id,
                "assigned_game_ids": assigned_ids,
            },
        )

        response_obj = AdminCreateUserResponse(
            id=user_id,
            email=email,
            full_name=full_name,
            role=payload.role,
            college_id=college_id,
            college_name=college_name,
            static_qr_code=static_qr_code,
            qr_token=static_qr_code,
            assigned_game_ids=assigned_ids,
            is_active=True,
        )
        if clean_idem is not None:
            raced = idem_svc.save(
                conn,
                actor_key=actor_key,
                endpoint=endpoint,
                key=clean_idem,
                payload_hash=payload_hash,
                status_code=201,
                response_body=response_obj.model_dump(),
            )
            if raced is not None:
                response_obj = AdminCreateUserResponse(**raced.response_body)
                was_replay = True

    if not was_replay:
        _invalidate_caches(cache)
        if payload.role == "student" and payload.college_id is None and payload.custom_college_name:
            _invalidate_catalog_caches(cache)
    assert response_obj is not None
    return response_obj


def update_user(
    db: Database,
    cache: Optional[CacheService],
    admin: AuthenticatedUser,
    user_id: int,
    payload: AdminUpdateUserRequest,
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> AdminUserDirectoryItem:
    """Admin-only edit of volunteer/student profile, password, active state, and game assignments."""
    new_email: Optional[str] = None
    if payload.email is not None:
        new_email = validate_college_email(payload.email, settings=settings, block_personal_emails=False)

    new_pw_hash: Optional[str] = None
    if payload.password is not None:
        new_pw_hash = hash_password(payload.password)

    should_invalidate_auth = False
    revoked_in_tx = False

    with db.transaction() as conn:
        existing = conn.fetchone_for_update("SELECT * FROM users WHERE id = ?", (int(user_id),))
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "USER_NOT_FOUND", "message": "User not found"},
            )

        target_role = str(existing["role"])
        if target_role == "admin" and int(user_id) != admin.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "CANNOT_MODIFY_OTHER_ADMIN",
                    "message": "Administrators cannot modify, deactivate, or reset the password of other admin accounts",
                },
            )
        if int(user_id) == admin.id and payload.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "CANNOT_DEACTIVATE_SELF",
                    "message": "Administrators cannot deactivate their own account",
                },
            )

        updated_full_name = (
            payload.full_name.strip() if payload.full_name is not None else str(existing["full_name"])
        )
        updated_email = new_email if new_email is not None else str(existing["email"])
        updated_pw_hash = new_pw_hash if new_pw_hash is not None else str(existing["password_hash"])
        updated_active = bool(payload.is_active) if payload.is_active is not None else bool(existing["is_active"])
        updated_college_id = (
            int(payload.college_id)
            if payload.college_id is not None
            else (int(existing["college_id"]) if existing.get("college_id") is not None else None)
        )
        updated_custom_college = (
            (payload.custom_college_name.strip() or None)
            if payload.custom_college_name is not None
            else (str(existing["custom_college_name"]) if existing.get("custom_college_name") else None)
        )
        raw_cc = payload.custom_cc_name if payload.custom_cc_name is not None else payload.cc_code
        updated_custom_cc = (
            (raw_cc.strip() or None)
            if raw_cc is not None
            else (str(existing["custom_cc_name"]) if existing.get("custom_cc_name") else None)
        )

        if payload.college_id is not None:
            col = conn.fetchone("SELECT id FROM colleges WHERE id = ?", (int(payload.college_id),))
            if col is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "COLLEGE_NOT_FOUND", "message": "College not found"},
                )

        now_expr = _now_expr(conn)
        try:
            conn.execute(
                f"""
                UPDATE users
                SET full_name = ?, email = ?, password_hash = ?, college_id = ?,
                    custom_college_name = ?, custom_cc_name = ?, is_active = ?, updated_at = {now_expr}
                WHERE id = ?
                """,
                (
                    updated_full_name,
                    updated_email,
                    updated_pw_hash,
                    updated_college_id,
                    updated_custom_college,
                    updated_custom_cc,
                    _bool_param(conn, updated_active),
                    int(user_id),
                ),
            )
        except DuplicateRecordError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "EMAIL_ALREADY_EXISTS", "message": "Email is already registered"},
            ) from exc

        if payload.game_ids is not None:
            if target_role != "volunteer":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_GAME_ASSIGNMENT",
                        "message": "Game assignments only apply to volunteer accounts",
                    },
                )
            assigned_ids = _validate_game_ids(conn, list(payload.game_ids))
            conn.execute("DELETE FROM volunteer_game_assignments WHERE volunteer_id = ?", (int(user_id),))
            if assigned_ids:
                conn.executemany(
                    "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
                    [(int(user_id), gid) for gid in assigned_ids],
                )

        if (
            new_email is not None
            or new_pw_hash is not None
            or payload.full_name is not None
            or payload.is_active is not None
        ):
            should_invalidate_auth = True

        changed_fields: list[str] = []
        if payload.full_name is not None:
            changed_fields.append("full_name")
        if payload.email is not None:
            changed_fields.append("email")
        if payload.password is not None:
            changed_fields.append("password")
        if payload.college_id is not None:
            changed_fields.append("college_id")
        if payload.custom_college_name is not None:
            changed_fields.append("custom_college_name")
        if payload.cc_code is not None:
            changed_fields.append("cc_code")
        if payload.custom_cc_name is not None:
            changed_fields.append("custom_cc_name")
        if payload.is_active is not None:
            changed_fields.append("is_active")
        if payload.game_ids is not None:
            changed_fields.append("game_ids")

        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="USER_UPDATED",
            entity_type="user",
            entity_id=str(user_id),
            outcome="success",
            ip_hash=ip_hash,
            details={
                "target_user_id": int(user_id),
                "target_role": target_role,
                "changed_fields": changed_fields,
                "is_active": updated_active,
                "game_ids": payload.game_ids,
            },
        )

        if not updated_active and bool(existing["is_active"]):
            revoke_all_user_sessions(conn, user_id)
            revoked_in_tx = True

        item = _fetch_user_directory_item(conn, user_id)

    if should_invalidate_auth and not revoked_in_tx:
        invalidate_user_auth_cache(user_id)

    _invalidate_caches(cache)
    assert item is not None
    return item


def _parse_game_ids_field(raw: str) -> list[int]:
    if not raw or not raw.strip():
        return []
    parts = [p.strip() for p in re.split(r"[;|,\s]+", raw.strip()) if p.strip()]
    ids: list[int] = []
    for p in parts:
        if not p.isdigit() or int(p) <= 0:
            raise ValueError(f"Invalid game_id '{p}'")
        gid = int(p)
        if gid not in ids:
            ids.append(gid)
    return ids


def import_users_csv(
    db: Database,
    cache: Optional[CacheService],
    admin: AuthenticatedUser,
    csv_text: str,
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> CSVImportResponse:
    """Validate and bulk import up to 2,000 student/volunteer rows with `USERS_BULK_IMPORTED` audit."""
    clean_csv = (csv_text or "").lstrip("\ufeff").strip()
    if not clean_csv:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMPTY_CSV", "message": "CSV payload must not be empty"},
        )

    reader = csv.DictReader(io.StringIO(clean_csv))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_CSV_HEADER", "message": "CSV header row is required"},
        )

    normalized_rows: list[tuple[int, dict[str, str]]] = []
    for idx, raw_row in enumerate(reader, start=2):
        clean_row = {
            str(k).strip().lower(): (str(v).strip() if v is not None else "")
            for k, v in raw_row.items()
            if k is not None
        }
        if not any(clean_row.values()):
            continue
        normalized_rows.append((idx, clean_row))
        if len(normalized_rows) > MAX_CSV_IMPORT_ROWS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "CSV_ROW_LIMIT_EXCEEDED",
                    "message": f"CSV import supports at most {MAX_CSV_IMPORT_ROWS} rows per batch",
                },
            )

    if not normalized_rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMPTY_CSV", "message": "CSV contains no data rows"},
        )

    requested_game_ids: set[int] = set()
    for _, row in normalized_rows:
        if (row.get("role") or "student").strip().lower() == "volunteer":
            raw_games = row.get("game_ids") or row.get("games") or ""
            try:
                requested_game_ids.update(_parse_game_ids_field(raw_games))
            except ValueError:
                pass

    with db.connection() as conn:
        existing_emails = {
            str(r["email"]).strip().lower()
            for r in conn.fetchall("SELECT LOWER(email) AS email FROM users")
        }
        colleges_rows = conn.fetchall("SELECT id, name, code FROM colleges")
        if requested_game_ids:
            sorted_gids = sorted(requested_game_ids)
            placeholders = ", ".join(["?"] * len(sorted_gids))
            games_rows = conn.fetchall(
                f"SELECT id FROM games WHERE id IN ({placeholders})",
                tuple(sorted_gids),
            )
        else:
            games_rows = []

    colleges_by_id = {int(c["id"]): c for c in colleges_rows}
    colleges_by_code = {str(c["code"]).strip().upper(): c for c in colleges_rows}
    colleges_by_name = {" ".join(str(c["name"]).split()).lower(): c for c in colleges_rows}
    valid_game_ids = {int(g["id"]) for g in games_rows}

    errors: list[CSVImportRowError] = []
    skipped_count = 0
    seen_batch_emails: set[str] = set()
    prepared_users: list[dict[str, Any]] = []

    for row_num, row in normalized_rows:
        full_name = (row.get("full_name") or row.get("name") or "").strip()
        raw_email = (row.get("email") or "").strip()
        password = row.get("password") or ""
        role = (row.get("role") or "student").strip().lower()

        if len(full_name) < 2:
            errors.append(CSVImportRowError(row_number=row_num, email=raw_email, error="full_name must be at least 2 characters"))
            continue

        try:
            email = validate_college_email(raw_email, settings=settings, block_personal_emails=False)
        except HTTPException as exc:
            msg = exc.detail["message"] if isinstance(exc.detail, dict) else "Invalid email"
            errors.append(CSVImportRowError(row_number=row_num, email=raw_email, error=str(msg)))
            continue

        if email in existing_emails or email in seen_batch_emails:
            skipped_count += 1
            continue

        if len(password) < 8:
            errors.append(CSVImportRowError(row_number=row_num, email=email, error="password must be at least 8 characters"))
            continue

        if role not in {"student", "volunteer"}:
            errors.append(CSVImportRowError(row_number=row_num, email=email, error="role must be 'student' or 'volunteer'"))
            continue

        college_id: Optional[int] = None
        college_code = "VOL"
        custom_college_name: Optional[str] = None
        custom_cc_name: Optional[str] = (row.get("cc_code") or row.get("custom_cc_name") or "").strip() or None
        game_ids: list[int] = []

        if role == "student":
            raw_cid = row.get("college_id", "")
            raw_ccode = row.get("college_code", "").upper()
            raw_cname = " ".join((row.get("college_name") or row.get("custom_college_name") or "").split())

            matched_college = None
            if raw_cid:
                if raw_cid.isdigit():
                    matched_college = colleges_by_id.get(int(raw_cid))
                if matched_college is None:
                    errors.append(CSVImportRowError(row_number=row_num, email=email, error=f"college_id '{raw_cid}' not found"))
                    continue
            elif raw_ccode:
                matched_college = colleges_by_code.get(raw_ccode)
                if matched_college is None and not raw_cname:
                    errors.append(CSVImportRowError(row_number=row_num, email=email, error=f"college_code '{raw_ccode}' not found"))
                    continue
            elif raw_cname:
                matched_college = colleges_by_name.get(raw_cname.lower())

            if matched_college is not None:
                college_id = int(matched_college["id"])
                college_code = str(matched_college["code"])
            elif len(raw_cname) >= 2:
                custom_college_name = raw_cname
                college_code = "CUST"
            else:
                errors.append(
                    CSVImportRowError(
                        row_number=row_num,
                        email=email,
                        error="student row requires valid college_id, college_code, or college_name",
                    )
                )
                continue
        else:
            raw_games = row.get("game_ids") or row.get("games") or ""
            try:
                game_ids = _parse_game_ids_field(raw_games)
            except ValueError as exc:
                errors.append(CSVImportRowError(row_number=row_num, email=email, error=str(exc)))
                continue
            missing_games = [gid for gid in game_ids if gid not in valid_game_ids]
            if missing_games:
                errors.append(
                    CSVImportRowError(
                        row_number=row_num,
                        email=email,
                        error=f"Unknown game_ids: {missing_games}",
                    )
                )
                continue

        # Hash Argon2id passwords before opening the DB write transaction
        pw_hash = hash_password(password)
        seen_batch_emails.add(email)
        prepared_users.append(
            {
                "row_num": row_num,
                "email": email,
                "full_name": full_name,
                "password_hash": pw_hash,
                "role": role,
                "college_id": college_id,
                "college_code": college_code,
                "custom_college_name": custom_college_name,
                "custom_cc_name": custom_cc_name,
                "game_ids": game_ids,
                "qr_secret": generate_qr_secret(),
            }
        )

    created_count = 0
    created_custom_college = False
    assignment_pairs: list[tuple[int, int]] = []
    with db.transaction() as conn:
        custom_college_cache: dict[str, tuple[int, str]] = {}
        for item in prepared_users:
            cid = item["college_id"]
            ccode = item["college_code"]
            if item["role"] == "student" and cid is None and item["custom_college_name"]:
                norm_key = item["custom_college_name"].lower()
                if norm_key in custom_college_cache:
                    cid, ccode = custom_college_cache[norm_key]
                else:
                    existing_col = conn.fetchone(
                        "SELECT id, code FROM colleges WHERE LOWER(TRIM(name)) = LOWER(?)",
                        (item["custom_college_name"],),
                    )
                    if existing_col is not None:
                        cid = int(existing_col["id"])
                        ccode = str(existing_col["code"])
                    else:
                        ccode = _generate_custom_college_code(item["custom_college_name"])
                        cid = conn.insert_and_get_id(
                            """
                            INSERT INTO colleges (name, code, cc_code, is_custom, approved)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                item["custom_college_name"],
                                ccode,
                                item["custom_cc_name"],
                                _bool_param(conn, True),
                                _bool_param(conn, True),
                            ),
                        )
                        created_custom_college = True
                    custom_college_cache[norm_key] = (cid, ccode)

            static_qr = generate_static_qr_code(ccode)
            user_id = None
            for attempt in range(5):
                try:
                    with conn.savepoint():
                        user_id = conn.insert_and_get_id(
                            """
                            INSERT INTO users (
                                email, full_name, password_hash, role, college_id,
                                custom_college_name, custom_cc_name, qr_secret, static_qr_code, is_active
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                item["email"],
                                item["full_name"],
                                item["password_hash"],
                                item["role"],
                                cid,
                                item["custom_college_name"],
                                item["custom_cc_name"],
                                item["qr_secret"],
                                static_qr,
                                _bool_param(conn, True),
                            ),
                        )
                    break
                except DuplicateRecordError as exc:
                    if "static_qr_code" in str(exc).lower() and attempt < 4:
                        static_qr = generate_static_qr_code(ccode)
                        continue
                    errors.append(
                        CSVImportRowError(
                            row_number=item["row_num"],
                            email=item["email"],
                            error="Duplicate email or static QR code conflict",
                        )
                    )
                    break
            if user_id is None:
                continue
            for gid in item["game_ids"]:
                assignment_pairs.append((user_id, gid))
            created_count += 1

        if assignment_pairs:
            conn.executemany(
                "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
                assignment_pairs,
            )

        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="USERS_BULK_IMPORTED",
            entity_type="user",
            entity_id=None,
            outcome="success",
            ip_hash=ip_hash,
            details={
                "total_rows": len(normalized_rows),
                "created_count": created_count,
                "skipped_count": skipped_count,
                "error_count": len(errors),
            },
        )

    if created_count > 0:
        _invalidate_caches(cache)
    if created_custom_college:
        _invalidate_catalog_caches(cache)

    return CSVImportResponse(
        total_rows=len(normalized_rows),
        created_count=created_count,
        skipped_count=skipped_count,
        error_count=len(errors),
        errors=errors,
    )


# ---------------------------------------------------------------------------
# 5. Cursor-Paginated Audit Logs & Volunteer Scan Summary
# ---------------------------------------------------------------------------
def list_audit_logs(
    db: Database,
    *,
    cursor: Optional[int] = None,
    limit: int = 50,
    actor_id: Optional[int] = None,
    action: Optional[str] = None,
) -> AuditLogsResponse:
    """Return cursor-paginated immutable audit logs plus volunteer QR scan totals."""
    clean_limit = max(1, min(200, int(limit)))
    where_clauses: list[str] = []
    params: list[Any] = []

    if cursor is not None and int(cursor) > 0:
        where_clauses.append("a.id < ?")
        params.append(int(cursor))

    if actor_id is not None:
        where_clauses.append("a.actor_id = ?")
        params.append(int(actor_id))

    if action is not None and action.strip():
        where_clauses.append("a.action = ?")
        params.append(action.strip())

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    with db.connection() as conn:
        rows = conn.fetchall(
            f"""
            SELECT
                a.id,
                a.request_id,
                a.actor_id,
                u.full_name AS actor_name,
                a.actor_role,
                a.action,
                a.entity_type,
                a.entity_id,
                a.outcome,
                a.reason_code,
                a.details_json,
                a.created_at
            FROM audit_logs a
            LEFT JOIN users u ON u.id = a.actor_id
            {where_sql}
            ORDER BY a.id DESC
            LIMIT ?
            """,
            (*params, clean_limit + 1),
        )
        scan_summary = get_volunteer_scan_counts(conn)

    has_more = len(rows) > clean_limit
    page_rows = rows[:clean_limit]
    next_cursor = int(page_rows[-1]["id"]) if has_more and page_rows else None

    items = [
        AuditLogItem(
            id=int(r["id"]),
            request_id=str(r["request_id"]),
            actor_id=int(r["actor_id"]) if r.get("actor_id") is not None else None,
            actor_name=str(r["actor_name"]) if r.get("actor_name") else None,
            actor_role=str(r["actor_role"]),
            action=str(r["action"]),
            entity_type=str(r["entity_type"]),
            entity_id=str(r["entity_id"]) if r.get("entity_id") is not None else None,
            outcome=str(r["outcome"]),
            reason_code=str(r["reason_code"]),
            details=_parse_json_dict(r.get("details_json")),
            created_at=str(r["created_at"]),
        )
        for r in page_rows
    ]
    return AuditLogsResponse(
        items=items,
        next_cursor=next_cursor,
        volunteer_scan_summary=scan_summary,
    )


# ---------------------------------------------------------------------------
# 6. Persisted Audit Mode (`system_state.audit_mode`) & Admin TOTP 2FA
# ---------------------------------------------------------------------------
def get_audit_mode(db: Database) -> AuditModeResponse:
    """Return current persisted `audit_mode` state from `system_state`."""
    with db.connection() as conn:
        row = conn.fetchone(
            "SELECT value_json, updated_by, updated_at FROM system_state WHERE key = ?",
            ("audit_mode",),
        )
    if row is None:
        return AuditModeResponse(enabled=False, read_only_freeze=False)

    parsed = _parse_json_dict(row.get("value_json"))
    return AuditModeResponse(
        enabled=bool(parsed.get("enabled", False)),
        read_only_freeze=bool(parsed.get("read_only_freeze", False)),
        updated_by=(
            int(row["updated_by"])
            if row.get("updated_by") is not None
            else (int(parsed["updated_by"]) if parsed.get("updated_by") is not None else None)
        ),
        updated_at=str(row.get("updated_at") or parsed.get("updated_at") or "") or None,
    )


def set_audit_mode(
    db: Database,
    admin: AuthenticatedUser,
    *,
    enabled: bool,
    read_only_freeze: bool,
    request_id: str = "",
    ip_hash: str = "",
    cache: Optional[CacheService] = None,
) -> AuditModeResponse:
    """Persist `audit_mode` in `system_state` and write `AUDIT_MODE_TOGGLED` audit log."""
    now_iso = _utc_now_iso()
    state_payload = {
        "enabled": bool(enabled),
        "read_only_freeze": bool(read_only_freeze),
        "updated_by": int(admin.id),
        "updated_at": now_iso,
    }
    state_json = json.dumps(state_payload, separators=(",", ":"))

    with db.transaction() as conn:
        prev_row = conn.fetchone("SELECT value_json FROM system_state WHERE key = ?", ("audit_mode",))
        prev_state = _parse_json_dict(prev_row.get("value_json")) if prev_row else {"enabled": False, "read_only_freeze": False}

        conn.execute(
            """
            INSERT INTO system_state (key, value_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            ("audit_mode", state_json, int(admin.id), now_iso),
        )
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="AUDIT_MODE_TOGGLED",
            entity_type="system_state",
            entity_id="audit_mode",
            outcome="success",
            ip_hash=ip_hash,
            details={
                "previous": {
                    "enabled": bool(prev_state.get("enabled", False)),
                    "read_only_freeze": bool(prev_state.get("read_only_freeze", False)),
                },
                "current": {
                    "enabled": bool(enabled),
                    "read_only_freeze": bool(read_only_freeze),
                },
            },
        )

    if SESSION_STORE is not None:
        new_state = {
            "enabled": bool(enabled),
            "read_only_freeze": bool(read_only_freeze),
        }
        if hasattr(SESSION_STORE, "invalidate_audit_mode"):
            SESSION_STORE.invalidate_audit_mode(cache)
        if hasattr(SESSION_STORE, "set_audit_mode"):
            SESSION_STORE.set_audit_mode(cache, new_state)

    return AuditModeResponse(
        enabled=bool(enabled),
        read_only_freeze=bool(read_only_freeze),
        updated_by=admin.id,
        updated_at=now_iso,
    )


def setup_admin_totp(
    db: Database,
    admin: AuthenticatedUser,
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
) -> TOTPSetupResponse:
    """Generate and stage a pending RFC 6238 TOTP secret for `admin` until confirmed."""
    cfg = settings or get_settings()
    issuer = cfg.admin_totp_issuer or "EnvisionQR"
    secret = generate_totp_secret()
    uri = totp_uri(secret, account_name=admin.email, issuer=issuer)
    now_iso = _utc_now_iso()
    pending_key = f"pending_totp:{int(admin.id)}"
    pending_json = json.dumps({"secret": secret, "created_at": now_iso}, separators=(",", ":"))

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO system_state (key, value_json, updated_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (pending_key, pending_json, int(admin.id), now_iso),
        )
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="TOTP_SETUP_INITIATED",
            entity_type="user",
            entity_id=str(admin.id),
            outcome="success",
            ip_hash=ip_hash,
            details={"issuer": issuer},
        )

    return TOTPSetupResponse(secret=secret, otpauth_uri=uri, issuer=issuer)


def confirm_admin_totp(
    db: Database,
    admin: AuthenticatedUser,
    code: str,
    *,
    request_id: str = "",
    ip_hash: str = "",
) -> TOTPConfirmResponse:
    """Verify 6-digit TOTP code against staged secret and activate 2FA on the admin user."""
    pending_key = f"pending_totp:{int(admin.id)}"
    with db.connection() as conn:
        row = conn.fetchone("SELECT value_json FROM system_state WHERE key = ?", (pending_key,))

    pending_data = _parse_json_dict(row.get("value_json")) if row is not None else {}
    pending_secret = str(pending_data.get("secret") or "").strip()
    if not pending_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "TOTP_SETUP_REQUIRED",
                "message": "Initiate TOTP setup before confirming a verification code",
            },
        )

    if not verify_totp(pending_secret, code):
        with db.transaction() as conn:
            record_audit_event(
                conn,
                request_id=request_id,
                actor_id=admin.id,
                actor_role=admin.role,
                action="TOTP_CONFIRM_FAILED",
                entity_type="user",
                entity_id=str(admin.id),
                outcome="failure",
                reason_code="INVALID_TOTP",
                ip_hash=ip_hash,
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_TOTP", "message": "Invalid TOTP verification code"},
        )

    other_session_ids: list[str] = []
    with db.transaction() as conn:
        now_expr = _now_expr(conn)
        conn.execute(
            f"UPDATE users SET totp_secret = ?, updated_at = {now_expr} WHERE id = ?",
            (pending_secret, int(admin.id)),
        )
        conn.execute("DELETE FROM system_state WHERE key = ?", (pending_key,))

        now_iso = _utc_now_iso()
        if admin.session_id:
            sess_rows = conn.fetchall(
                "SELECT id FROM sessions WHERE user_id = ? AND revoked_at IS NULL AND id != ?",
                (int(admin.id), str(admin.session_id)),
            )
            other_session_ids = [str(r["id"]) for r in sess_rows]
            if other_session_ids:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL AND id != ?",
                    (now_iso, int(admin.id), str(admin.session_id)),
                )
        else:
            sess_rows = conn.fetchall(
                "SELECT id FROM sessions WHERE user_id = ? AND revoked_at IS NULL",
                (int(admin.id),),
            )
            other_session_ids = [str(r["id"]) for r in sess_rows]
            if other_session_ids:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now_iso, int(admin.id)),
                )

        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=admin.id,
            actor_role=admin.role,
            action="TOTP_ENABLED",
            entity_type="user",
            entity_id=str(admin.id),
            outcome="success",
            ip_hash=ip_hash,
            details={"revoked_other_sessions": len(other_session_ids)},
        )

    for sid in other_session_ids:
        invalidate_session_cache(sid, mark_revoked=True)
    invalidate_user_auth_cache(admin.id)
    return TOTPConfirmResponse(enabled=True)
