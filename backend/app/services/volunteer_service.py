"""Volunteer operations, ACID participation scoring, idempotency, and privacy-safe history."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Optional

from fastapi import HTTPException, status

from ..cache import CacheService
from ..config import Settings
from ..db import DBConnection, Database, DuplicateRecordError
from ..middleware import IdempotencyService
from ..schemas import (
    AssignedGameItem,
    ParticipationSubmitResponse,
    QRVerifyResponse,
    VolunteerHistoryItem,
    VolunteerHistoryResponse,
    VolunteerProfileResponse,
)
from ..security import AuthenticatedUser, enforce_not_audit_frozen
from .audit_service import record_audit_event, record_low_risk_audit_bg
from .qr_service import record_qr_scan_and_audit, resolve_and_verify_qr

logger = logging.getLogger("envision.volunteer")

POINTS_BY_RESULT: dict[str, int] = {
    "winner": 10,
    "participant": 5,
}

RESULT_LABELS: dict[str, str] = {
    "winner": "winner",
    "participant": "participant",
}

_MAX_LIVE_GRAPH_HOOKS = 64
_HOOKS_LOCK = threading.RLock()
_LIVE_GRAPH_HOOKS: list[Callable[[dict[str, Any]], None]] = []
_DEFAULT_IDEMPOTENCY_SERVICE = IdempotencyService()


def register_live_graph_hook(callback: Callable[[dict[str, Any]], None]) -> None:
    """Register a bounded callback notified after a participation commits."""
    if not callable(callback):
        raise TypeError("live_graph hook must be callable")
    with _HOOKS_LOCK:
        if callback in _LIVE_GRAPH_HOOKS:
            return
        while len(_LIVE_GRAPH_HOOKS) >= _MAX_LIVE_GRAPH_HOOKS:
            _LIVE_GRAPH_HOOKS.pop(0)
        _LIVE_GRAPH_HOOKS.append(callback)


def unregister_live_graph_hook(callback: Callable[[dict[str, Any]], None]) -> None:
    """Remove a previously registered live_graph callback."""
    with _HOOKS_LOCK:
        if callback in _LIVE_GRAPH_HOOKS:
            _LIVE_GRAPH_HOOKS.remove(callback)


def clear_live_graph_hooks() -> None:
    """Clear all registered live_graph callbacks (useful for test isolation)."""
    with _HOOKS_LOCK:
        _LIVE_GRAPH_HOOKS.clear()


def _notify_live_graph(
    event_payload: dict[str, Any],
    extra_hook: Optional[Callable[[dict[str, Any]], None]] = None,
) -> None:
    with _HOOKS_LOCK:
        hooks = list(_LIVE_GRAPH_HOOKS)
    if extra_hook is not None and extra_hook not in hooks:
        hooks.append(extra_hook)

    for hook in hooks:
        try:
            hook(event_payload)
        except Exception as exc:
            logger.warning(
                json.dumps(
                    {
                        "event": "live_graph_hook_error",
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                    default=str,
                )
            )


def _true_literal(conn_or_db: Any) -> str:
    is_pg = (
        conn_or_db.backend == "postgres"
        if isinstance(conn_or_db, DBConnection)
        else bool(conn_or_db.is_postgres)
    )
    return "TRUE" if is_pg else "1"


def _bool_param(conn: DBConnection, value: bool) -> Any:
    return bool(value) if conn.backend == "postgres" else (1 if value else 0)


def _qr_rejection_http_error(reason: str, message: str) -> HTTPException:
    if reason == "expired":
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "QR_EXPIRED", "message": message},
        )
    if reason in {"invalid_signature", "malformed_signature"}:
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "QR_INVALID_SIGNATURE", "message": message},
        )
    if reason == "static_qr_disabled":
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "QR_STATIC_DISABLED", "message": message},
        )
    if reason == "student_inactive":
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "STUDENT_INACTIVE", "message": message},
        )
    if reason in {"student_not_found", "invalid_static_code"}:
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "INVALID_QR", "message": message},
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"code": "QR_MALFORMED", "message": message},
    )


def get_assigned_games(db: Database, volunteer_id: int) -> list[AssignedGameItem]:
    """Return active games assigned to `volunteer_id`."""
    active_literal = _true_literal(db)
    with db.connection() as conn:
        rows = conn.fetchall(
            f"""
            SELECT
                g.id AS game_id,
                g.name AS game_name,
                g.category,
                g.description,
                g.winner_points,
                g.participant_points
            FROM volunteer_game_assignments vga
            JOIN games g ON g.id = vga.game_id
            WHERE vga.volunteer_id = ? AND g.is_active = {active_literal}
            ORDER BY g.name ASC
            """,
            (int(volunteer_id),),
        )
    return [
        AssignedGameItem(
            game_id=int(r["game_id"]),
            game_name=str(r["game_name"]),
            category=str(r["category"]),
            description=str(r["description"]),
            winner_points=int(r["winner_points"]),
            participant_points=int(r["participant_points"]),
        )
        for r in rows
    ]


def get_volunteer_profile(db: Database, user: AuthenticatedUser) -> VolunteerProfileResponse:
    """Return read-only locked volunteer profile with assigned games."""
    if user.role != "volunteer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Volunteer role required"},
        )
    games = get_assigned_games(db, user.id)
    return VolunteerProfileResponse(
        id=user.id,
        full_name=user.full_name,
        email=user.email,
        role="volunteer",
        assigned_games=games,
        locked=True,
    )


def verify_volunteer_game_assignment(
    conn: DBConnection,
    volunteer_id: int,
    game_id: int,
    *,
    request_id: str = "",
    ip_hash: str = "",
) -> dict[str, Any]:
    """Verify game exists, is active, and is assigned to `volunteer_id`."""
    game = conn.fetchone(
        """
        SELECT
            g.id,
            g.name,
            g.category,
            g.description,
            g.winner_points,
            g.participant_points,
            g.is_active,
            vga.volunteer_id AS assigned_volunteer_id
        FROM games g
        LEFT JOIN volunteer_game_assignments vga
            ON vga.game_id = g.id AND vga.volunteer_id = ?
        WHERE g.id = ?
        """,
        (int(volunteer_id), int(game_id)),
    )
    if game is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "GAME_NOT_FOUND", "message": "Game not found"},
        )
    if not bool(game["is_active"]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "GAME_INACTIVE", "message": "Game is not active"},
        )
    if game.pop("assigned_volunteer_id", None) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "UNASSIGNED_GAME", "message": "Volunteer is not assigned to this game"},
        )
    return game


def _record_assignment_rejection_audit(
    db: Database,
    *,
    volunteer_id: int,
    game_id: int,
    action: str,
    reason_code: str,
    request_id: str,
    ip_hash: str,
) -> None:
    with db.transaction() as conn:
        record_audit_event(
            conn,
            request_id=request_id,
            actor_id=int(volunteer_id),
            actor_role="volunteer",
            action=action,
            entity_type="game",
            entity_id=str(game_id),
            outcome="rejected",
            reason_code=reason_code,
            ip_hash=ip_hash,
            details={"volunteer_id": int(volunteer_id), "game_id": int(game_id)},
        )


def _flush_qr_verified_bg(
    db: Database,
    *,
    volunteer_id: int,
    game_id: int,
    qr_result: Any,
    scan_outcome: str,
    scan_reason: str,
    request_id: str,
    ip_hash: str,
    extra_details: dict[str, Any],
) -> None:
    try:
        with db.transaction() as conn:
            record_qr_scan_and_audit(
                conn,
                volunteer_id=volunteer_id,
                game_id=game_id,
                qr_result=qr_result,
                scan_outcome=scan_outcome,
                scan_reason=scan_reason,
                request_id=request_id,
                ip_hash=ip_hash,
                extra_details=extra_details,
            )
    except Exception as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "qr_verified_bg_flush_failed",
                    "error_type": type(exc).__name__,
                }
            )
        )


def verify_qr_for_game(
    db: Database,
    volunteer_id: int,
    qr_token: str,
    game_id: int,
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
    allow_static: Optional[bool] = None,
    current_bucket: Optional[int] = None,
    background_tasks: Any = None,
) -> QRVerifyResponse:
    """Verify student QR token for an assigned game; defer valid read-only audit log when enabled."""
    clean_token = (qr_token or "").strip()
    rejected_qr_res: Any = None
    rejected_game: Optional[dict[str, Any]] = None

    try:
        ctx = db.connection() if background_tasks is not None else db.transaction()
        with ctx as conn:
            game = verify_volunteer_game_assignment(
                conn,
                volunteer_id,
                game_id,
                request_id=request_id,
                ip_hash=ip_hash,
            )
            qr_res = resolve_and_verify_qr(
                conn,
                qr_token=clean_token,
                settings=settings,
                allow_static=allow_static,
                current_bucket=current_bucket,
                lock_student=False,
            )

            if not qr_res.valid:
                if background_tasks is not None:
                    # Defer audit write until after exiting the read connection to avoid pool self-deadlock.
                    rejected_qr_res = qr_res
                    rejected_game = game
                else:
                    record_qr_scan_and_audit(
                        conn,
                        volunteer_id=volunteer_id,
                        game_id=game_id,
                        qr_result=qr_res,
                        request_id=request_id,
                        ip_hash=ip_hash,
                    )
                    return QRVerifyResponse(
                        valid=False,
                        eligible=False,
                        game_id=int(game["id"]),
                        game_name=str(game["name"]),
                        message=qr_res.message,
                    )
            else:
                valid_literal = _true_literal(conn)
                existing = conn.fetchone(
                    f"""
                    SELECT id, result
                    FROM participations
                    WHERE student_id = ? AND game_id = ? AND is_valid = {valid_literal}
                    """,
                    (qr_res.student_id, int(game_id)),
                )

                already_participated = existing is not None
                existing_result = str(existing["result"]) if existing is not None else None
                scan_outcome = "already_participated" if already_participated else "verified"
                scan_reason = "already_participated" if already_participated else "ok"
                extra = {
                    "eligible": not already_participated,
                    "already_participated": already_participated,
                }

                if background_tasks is not None:
                    background_tasks.add_task(
                        _flush_qr_verified_bg,
                        db,
                        volunteer_id=volunteer_id,
                        game_id=game_id,
                        qr_result=qr_res,
                        scan_outcome=scan_outcome,
                        scan_reason=scan_reason,
                        request_id=request_id,
                        ip_hash=ip_hash,
                        extra_details=extra,
                    )
                else:
                    record_qr_scan_and_audit(
                        conn,
                        volunteer_id=volunteer_id,
                        game_id=game_id,
                        qr_result=qr_res,
                        scan_outcome=scan_outcome,
                        scan_reason=scan_reason,
                        request_id=request_id,
                        ip_hash=ip_hash,
                        extra_details=extra,
                    )

                if already_participated:
                    return QRVerifyResponse(
                        valid=True,
                        eligible=False,
                        student_id=qr_res.student_id,
                        student_name=qr_res.student_name,
                        college_name=qr_res.college_name,
                        game_id=int(game["id"]),
                        game_name=str(game["name"]),
                        already_participated=True,
                        existing_result=existing_result,  # type: ignore[arg-type]
                        message="Student has already participated in this game",
                    )

                return QRVerifyResponse(
                    valid=True,
                    eligible=True,
                    student_id=qr_res.student_id,
                    student_name=qr_res.student_name,
                    college_name=qr_res.college_name,
                    game_id=int(game["id"]),
                    game_name=str(game["name"]),
                    already_participated=False,
                    existing_result=None,
                    message="Student verified and eligible to participate",
                )

        if rejected_qr_res is not None and rejected_game is not None:
            with db.transaction() as tx_conn:
                record_qr_scan_and_audit(
                    tx_conn,
                    volunteer_id=volunteer_id,
                    game_id=game_id,
                    qr_result=rejected_qr_res,
                    request_id=request_id,
                    ip_hash=ip_hash,
                )
            return QRVerifyResponse(
                valid=False,
                eligible=False,
                game_id=int(rejected_game["id"]),
                game_name=str(rejected_game["name"]),
                message=rejected_qr_res.message,
            )
    except HTTPException as exc:
        code = (
            str(exc.detail.get("code"))
            if isinstance(exc.detail, dict) and "code" in exc.detail
            else f"HTTP_{exc.status_code}"
        )
        _record_assignment_rejection_audit(
            db,
            volunteer_id=volunteer_id,
            game_id=game_id,
            action="QR_REJECTED",
            reason_code=code,
            request_id=request_id,
            ip_hash=ip_hash,
        )
        raise


def submit_participation(
    db: Database,
    cache: Optional[CacheService],
    volunteer_id: int,
    qr_token: str,
    game_id: int,
    result: str,
    idempotency_key: str,
    notes: str = "",
    *,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
    endpoint: str = "/api/volunteer/participation",
    allow_static: Optional[bool] = None,
    current_bucket: Optional[int] = None,
    idempotency_service: Optional[IdempotencyService] = None,
    live_graph_hook: Optional[Callable[[dict[str, Any]], None]] = None,
    skip_freeze_check: bool = False,
) -> ParticipationSubmitResponse:
    """Record a student participation in a single ACID transaction with idempotency & audit logs."""
    if result not in POINTS_BY_RESULT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_RESULT", "message": "Invalid game result"},
        )

    clean_idem = (idempotency_key or "").strip()
    if len(clean_idem) < 4:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "Idempotency-Key (minimum 4 characters) is required",
            },
        )

    if not skip_freeze_check:
        enforce_not_audit_frozen(
            db,
            actor_id=int(volunteer_id),
            actor_role="volunteer",
            request_id=request_id,
            ip_hash=ip_hash,
            endpoint=endpoint,
            method="POST",
        )

    clean_token = (qr_token or "").strip()
    clean_notes = (notes or "").strip()
    idem_svc = idempotency_service or _DEFAULT_IDEMPOTENCY_SERVICE
    actor_key = f"volunteer:{int(volunteer_id)}"
    payload_hash = idem_svc.compute_payload_hash(
        {
            "qr_token": clean_token,
            "game_id": int(game_id),
            "result": result,
            "notes": clean_notes,
        }
    )

    pending_error: Optional[HTTPException] = None
    committed_response: Optional[ParticipationSubmitResponse] = None
    live_event_payload: Optional[dict[str, Any]] = None
    was_replay = False

    try:
        with db.transaction() as conn:
            game = verify_volunteer_game_assignment(
                conn,
                volunteer_id,
                game_id,
                request_id=request_id,
                ip_hash=ip_hash,
            )

            replay = idem_svc.check(
                conn,
                actor_key=actor_key,
                endpoint=endpoint,
                key=clean_idem,
                payload_hash=payload_hash,
            )
            if replay is not None:
                body = dict(replay.response_body)
                body["idempotent_replay"] = True
                committed_response = ParticipationSubmitResponse(**body)
                was_replay = True
            else:
                qr_res = resolve_and_verify_qr(
                    conn,
                    qr_token=clean_token,
                    settings=settings,
                    allow_static=allow_static,
                    current_bucket=current_bucket,
                    lock_student=True,
                )
                if not qr_res.valid:
                    record_qr_scan_and_audit(
                        conn,
                        volunteer_id=volunteer_id,
                        game_id=game_id,
                        qr_result=qr_res,
                        request_id=request_id,
                        ip_hash=ip_hash,
                    )
                    pending_error = _qr_rejection_http_error(qr_res.reason, qr_res.message)
                else:
                    valid_literal = _true_literal(conn)
                    existing_active = conn.fetchone(
                        f"""
                        SELECT id
                        FROM participations
                        WHERE student_id = ? AND game_id = ? AND is_valid = {valid_literal}
                        """,
                        (qr_res.student_id, int(game_id)),
                    )
                    if existing_active is not None:
                        record_qr_scan_and_audit(
                            conn,
                            volunteer_id=volunteer_id,
                            game_id=game_id,
                            qr_result=qr_res,
                            scan_outcome="duplicate_rejected",
                            scan_reason="already_participated",
                            request_id=request_id,
                            ip_hash=ip_hash,
                        )
                        record_audit_event(
                            conn,
                            request_id=request_id,
                            actor_id=int(volunteer_id),
                            actor_role="volunteer",
                            action="PARTICIPATION_REJECTED",
                            entity_type="participation",
                            entity_id=str(existing_active["id"]),
                            outcome="rejected",
                            reason_code="DUPLICATE_PARTICIPATION",
                            ip_hash=ip_hash,
                            details={
                                "student_id": qr_res.student_id,
                                "game_id": int(game_id),
                                "existing_participation_id": int(existing_active["id"]),
                            },
                        )
                        pending_error = HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "DUPLICATE_PARTICIPATION",
                                "message": "Duplicate participation: student has already participated in this game",
                            },
                        )
                    else:
                        authoritative_points = (
                            int(game["winner_points"])
                            if result == "winner"
                            else int(game["participant_points"])
                        )
                        participation_id = conn.insert_and_get_id(
                            """
                            INSERT INTO participations (
                                student_id, game_id, volunteer_id, result, points,
                                is_valid, idempotency_key, notes
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                qr_res.student_id,
                                int(game_id),
                                int(volunteer_id),
                                result,
                                authoritative_points,
                                _bool_param(conn, True),
                                clean_idem,
                                clean_notes,
                            ),
                        )

                        record_qr_scan_and_audit(
                            conn,
                            volunteer_id=volunteer_id,
                            game_id=game_id,
                            qr_result=qr_res,
                            scan_outcome="submitted",
                            scan_reason="ok",
                            request_id=request_id,
                            ip_hash=ip_hash,
                            extra_details={"participation_id": participation_id},
                        )
                        record_audit_event(
                            conn,
                            request_id=request_id,
                            actor_id=int(volunteer_id),
                            actor_role="volunteer",
                            action="PARTICIPATION_RECORDED",
                            entity_type="participation",
                            entity_id=str(participation_id),
                            outcome="success",
                            reason_code="OK",
                            ip_hash=ip_hash,
                            details={
                                "student_id": qr_res.student_id,
                                "college_id": qr_res.college_id,
                                "game_id": int(game_id),
                                "result": result,
                                "points": authoritative_points,
                                "idempotency_key": clean_idem,
                            },
                        )

                        response_obj = ParticipationSubmitResponse(
                            participation_id=participation_id,
                            student_name=qr_res.student_name or "",
                            college_name=qr_res.college_name or "",
                            game_name=str(game["name"]),
                            result=result,  # type: ignore[arg-type]
                            points_awarded=authoritative_points,
                            idempotent_replay=False,
                            message=(
                                f"Recorded {result} (+{authoritative_points} pts) "
                                f"for {qr_res.college_name or 'student'}"
                            ),
                        )
                        raced = idem_svc.save(
                            conn,
                            actor_key=actor_key,
                            endpoint=endpoint,
                            key=clean_idem,
                            payload_hash=payload_hash,
                            status_code=200,
                            response_body=response_obj.model_dump(),
                        )
                        if raced is not None:
                            body = dict(raced.response_body)
                            body["idempotent_replay"] = True
                            committed_response = ParticipationSubmitResponse(**body)
                            was_replay = True
                        else:
                            committed_response = response_obj
                            live_event_payload = {
                                "event": "participation_recorded",
                                "request_id": request_id,
                                "participation_id": participation_id,
                                "student_id": qr_res.student_id,
                                "college_id": qr_res.college_id,
                                "game_id": int(game_id),
                                "volunteer_id": int(volunteer_id),
                                "result": result,
                                "points": authoritative_points,
                            }
    except DuplicateRecordError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DUPLICATE_PARTICIPATION",
                "message": "Duplicate participation: student has already participated in this game",
            },
        ) from exc
    except HTTPException as exc:
        code = (
            str(exc.detail.get("code"))
            if isinstance(exc.detail, dict) and "code" in exc.detail
            else f"HTTP_{exc.status_code}"
        )
        if code in {"GAME_NOT_FOUND", "GAME_INACTIVE", "UNASSIGNED_GAME"}:
            _record_assignment_rejection_audit(
                db,
                volunteer_id=volunteer_id,
                game_id=game_id,
                action="PARTICIPATION_REJECTED",
                reason_code=code,
                request_id=request_id,
                ip_hash=ip_hash,
            )
        raise

    if pending_error is not None:
        raise pending_error

    assert committed_response is not None

    if not was_replay:
        if cache is not None:
            cache.invalidate_competition_caches()
        if live_event_payload is not None:
            _notify_live_graph(live_event_payload, extra_hook=live_graph_hook)

    return committed_response


def get_volunteer_history(db: Database, volunteer_id: int) -> VolunteerHistoryResponse:
    """Return privacy-restricted scan/submission history (student name + marks only, no PII)."""
    with db.connection() as conn:
        rows = conn.fetchall(
            """
            SELECT
                p.id AS participation_id,
                s.full_name AS student_name,
                g.name AS game_name,
                p.result,
                p.points AS points_awarded,
                p.is_valid,
                p.created_at
            FROM participations p
            JOIN users s ON s.id = p.student_id
            JOIN games g ON g.id = p.game_id
            WHERE p.volunteer_id = ?
            ORDER BY p.created_at DESC, p.id DESC
            """,
            (int(volunteer_id),),
        )
    items = [
        VolunteerHistoryItem(
            participation_id=int(r["participation_id"]),
            student_name=str(r["student_name"]),
            game_name=str(r["game_name"]),
            result=str(r["result"]),  # type: ignore[arg-type]
            points_awarded=int(r["points_awarded"]),
            is_valid=bool(r["is_valid"]),
            created_at=str(r["created_at"]),
        )
        for r in rows
    ]
    return VolunteerHistoryResponse(items=items)
