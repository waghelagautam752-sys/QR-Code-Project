"""Rotating HMAC-SHA256 QR issuance, verification, and scan audit service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any, Literal, Optional

from fastapi import HTTPException, status

from ..config import Settings, get_settings
from ..db import DBConnection, Database
from ..schemas import StudentQRResponse
from ..security import (
    AuthenticatedUser,
    _is_static_qr_allowed,
    get_qr_bucket,
    parse_qr_token,
    sign_qr_token,
    verify_qr_token,
)
from ..seed import generate_qr_secret
from .audit_service import record_audit_event

logger = logging.getLogger("envision.qr")


@dataclass(frozen=True)
class QRResolutionResult:
    """Normalized outcome of resolving and cryptographically verifying a student QR pass."""

    valid: bool
    token_kind: Literal["rotating", "static", "invalid"]
    token_status: str
    reason: str
    student_id: Optional[int] = None
    student_name: Optional[str] = None
    college_id: Optional[int] = None
    college_name: Optional[str] = None
    parsed_student_id: Optional[int] = None
    message: str = ""


_REASON_MESSAGES: dict[str, str] = {
    "ok": "Student QR verified",
    "malformed": "Invalid or malformed QR pass",
    "malformed_signature": "Invalid or malformed QR pass signature",
    "invalid_signature": "QR pass signature is invalid or tampered",
    "expired": "QR pass has expired. Ask the student to refresh their live QR pass.",
    "student_not_found": "Invalid student QR pass",
    "student_inactive": "Student account is inactive",
    "missing_secret": "Student QR secret is not configured",
    "static_qr_disabled": "Static QR fallback is disabled; scan the student's live rotating QR pass",
    "invalid_static_code": "Invalid student QR pass",
    "missing_static_code": "Invalid student QR pass",
}


def _resolve_college_name(row: dict[str, Any]) -> str:
    return str(row.get("college_name") or row.get("custom_college_name") or "").strip()


def issue_student_qr(
    db: Database,
    user: AuthenticatedUser,
    settings: Optional[Settings] = None,
    *,
    for_time: Optional[int] = None,
) -> StudentQRResponse:
    """Issue a 30s rotating `env2` HMAC-SHA256 QR pass for the authenticated student."""
    if user.role != "student":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Only students can access a student QR pass"},
        )

    college_name = (user.college_name or user.custom_college_name or "").strip()
    if not college_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "COLLEGE_NOT_ASSIGNED", "message": "Student has no assigned college"},
        )

    cfg = settings or get_settings()
    qr_secret = (user.qr_secret or "").strip()
    if not qr_secret:
        with db.connection() as conn:
            row = conn.fetchone(
                "SELECT qr_secret, is_active FROM users WHERE id = ? AND role = 'student'",
                (user.id,),
            )
        if row is None or not bool(row["is_active"]):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "USER_INACTIVE", "message": "Student account not found or inactive"},
            )
        qr_secret = str(row["qr_secret"] or "").strip()
        if not qr_secret:
            with db.transaction() as conn:
                locked = conn.fetchone_for_update(
                    "SELECT qr_secret, is_active FROM users WHERE id = ? AND role = 'student'",
                    (user.id,),
                )
                if locked is None or not bool(locked["is_active"]):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={"code": "USER_INACTIVE", "message": "Student account not found or inactive"},
                    )
                qr_secret = str(locked["qr_secret"] or "").strip()
                if not qr_secret:
                    qr_secret = generate_qr_secret()
                    conn.execute(
                        "UPDATE users SET qr_secret = ? WHERE id = ?",
                        (qr_secret, user.id),
                    )

    rotation_s = max(5, int(cfg.qr_rotation_seconds))
    now_ts = int(time.time()) if for_time is None else int(for_time)
    bucket = get_qr_bucket(for_time=now_ts, rotation_seconds=rotation_s)
    token = sign_qr_token(
        user.id,
        qr_secret,
        bucket=bucket,
        settings=cfg,
        rotation_seconds=rotation_s,
    )
    issued_ts = bucket * rotation_s
    issued_dt = datetime.fromtimestamp(issued_ts, tz=timezone.utc)
    expires_dt = datetime.fromtimestamp(issued_ts + rotation_s, tz=timezone.utc)

    return StudentQRResponse(
        student_name=user.full_name,
        college_name=college_name,
        qr_token=token,
        issued_at=issued_dt.isoformat(),
        expires_at=expires_dt.isoformat(),
        refresh_after_s=rotation_s,
    )


def resolve_and_verify_qr(
    conn: DBConnection,
    *,
    qr_token: str,
    settings: Optional[Settings] = None,
    allow_static: Optional[bool] = None,
    current_bucket: Optional[int] = None,
    lock_student: bool = False,
) -> QRResolutionResult:
    """Resolve student identity and verify rotating `env2` or config-gated static QR token."""
    cfg = settings or get_settings()
    clean_token = (qr_token or "").strip()
    if not clean_token:
        return QRResolutionResult(
            valid=False,
            token_kind="invalid",
            token_status="malformed",
            reason="malformed",
            message=_REASON_MESSAGES["malformed"],
        )

    if clean_token.startswith("env2."):
        parsed = parse_qr_token(clean_token)
        if parsed is None:
            return QRResolutionResult(
                valid=False,
                token_kind="invalid",
                token_status="malformed",
                reason="malformed",
                message=_REASON_MESSAGES["malformed"],
            )

        user_sql = (
            "SELECT u.id, u.full_name, u.college_id, u.custom_college_name, "
            "c.name AS college_name, u.qr_secret, u.static_qr_code, u.is_active "
            "FROM users u "
            "LEFT JOIN colleges c ON c.id = u.college_id "
            "WHERE u.id = ? AND u.role = 'student'"
        )
        # PostgreSQL forbids FOR UPDATE on the nullable side of a LEFT JOIN.
        if lock_student and conn.backend == "postgres":
            user_sql = f"{user_sql} FOR UPDATE OF u"
        student = conn.fetchone(user_sql, (parsed.student_id,))
        if student is None:
            return QRResolutionResult(
                valid=False,
                token_kind="rotating",
                token_status="student_not_found",
                reason="student_not_found",
                parsed_student_id=parsed.student_id,
                message=_REASON_MESSAGES["student_not_found"],
            )

        college_name = _resolve_college_name(student)

        student_id = int(student["id"])
        student_name = str(student["full_name"])
        college_id = int(student["college_id"]) if student.get("college_id") is not None else None

        if not bool(student["is_active"]):
            return QRResolutionResult(
                valid=False,
                token_kind="rotating",
                token_status="inactive_student",
                reason="student_inactive",
                student_id=student_id,
                student_name=student_name,
                college_id=college_id,
                college_name=college_name,
                parsed_student_id=parsed.student_id,
                message=_REASON_MESSAGES["student_inactive"],
            )

        ver = verify_qr_token(
            clean_token,
            qr_secret=str(student["qr_secret"] or ""),
            expected_student_id=student_id,
            settings=cfg,
            current_bucket=current_bucket,
        )
        if not ver.valid:
            return QRResolutionResult(
                valid=False,
                token_kind="rotating",
                token_status=ver.reason,
                reason=ver.reason,
                student_id=student_id,
                student_name=student_name,
                college_id=college_id,
                college_name=college_name,
                parsed_student_id=parsed.student_id,
                message=_REASON_MESSAGES.get(ver.reason, "Invalid QR pass"),
            )

        return QRResolutionResult(
            valid=True,
            token_kind="rotating",
            token_status="valid",
            reason="ok",
            student_id=student_id,
            student_name=student_name,
            college_id=college_id,
            college_name=college_name,
            parsed_student_id=parsed.student_id,
            message=_REASON_MESSAGES["ok"],
        )

    # Static QR fallback is disabled unless ALLOW_STATIC_QR_FALLBACK is explicitly enabled.
    static_allowed = _is_static_qr_allowed(cfg) if allow_static is None else bool(allow_static)
    if not static_allowed:
        return QRResolutionResult(
            valid=False,
            token_kind="static",
            token_status="static_qr_disabled",
            reason="static_qr_disabled",
            message=_REASON_MESSAGES["static_qr_disabled"],
        )

    static_sql = (
        "SELECT u.id, u.full_name, u.college_id, u.custom_college_name, "
        "c.name AS college_name, u.static_qr_code, u.is_active "
        "FROM users u "
        "LEFT JOIN colleges c ON c.id = u.college_id "
        "WHERE u.static_qr_code = ? AND u.role = 'student'"
    )
    # PostgreSQL forbids FOR UPDATE on the nullable side of a LEFT JOIN.
    if lock_student and conn.backend == "postgres":
        static_sql = f"{static_sql} FOR UPDATE OF u"
    student = conn.fetchone(static_sql, (clean_token,))
    if student is None:
        return QRResolutionResult(
            valid=False,
            token_kind="static",
            token_status="invalid_static_code",
            reason="invalid_static_code",
            message=_REASON_MESSAGES["invalid_static_code"],
        )

    college_name = _resolve_college_name(student)

    student_id = int(student["id"])
    student_name = str(student["full_name"])
    college_id = int(student["college_id"]) if student.get("college_id") is not None else None

    if not bool(student["is_active"]):
        return QRResolutionResult(
            valid=False,
            token_kind="static",
            token_status="inactive_student",
            reason="student_inactive",
            student_id=student_id,
            student_name=student_name,
            college_id=college_id,
            college_name=college_name,
            message=_REASON_MESSAGES["student_inactive"],
        )

    ver = verify_qr_token(
        clean_token,
        expected_student_id=student_id,
        expected_static_code=str(student["static_qr_code"] or ""),
        allow_static=True,
        settings=cfg,
    )
    if not ver.valid:
        return QRResolutionResult(
            valid=False,
            token_kind="static",
            token_status=ver.reason,
            reason=ver.reason,
            student_id=student_id,
            student_name=student_name,
            college_id=college_id,
            college_name=college_name,
            message=_REASON_MESSAGES.get(ver.reason, "Invalid QR pass"),
        )

    return QRResolutionResult(
        valid=True,
        token_kind="static",
        token_status="valid",
        reason="ok",
        student_id=student_id,
        student_name=student_name,
        college_id=college_id,
        college_name=college_name,
        message=_REASON_MESSAGES["ok"],
    )


def record_qr_scan_and_audit(
    conn: DBConnection,
    *,
    volunteer_id: int,
    game_id: int,
    qr_result: QRResolutionResult,
    scan_outcome: Optional[str] = None,
    scan_reason: Optional[str] = None,
    request_id: str = "",
    ip_hash: str = "",
    volunteer_role: str = "volunteer",
    extra_details: Optional[dict[str, Any]] = None,
) -> int:
    """Persist a scan event in `qr_scan_events` and a matching `QR_VERIFIED`/`QR_REJECTED` audit row."""
    effective_outcome = scan_outcome or ("verified" if qr_result.valid else "rejected")
    effective_reason = scan_reason if scan_reason is not None else qr_result.reason

    scan_event_id = conn.insert_and_get_id(
        """
        INSERT INTO qr_scan_events (
            volunteer_id, student_id, game_id, token_status, outcome, reason
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            int(volunteer_id),
            qr_result.student_id,
            int(game_id),
            qr_result.token_status[:32],
            effective_outcome[:32],
            effective_reason[:500],
        ),
    )

    audit_action = "QR_VERIFIED" if qr_result.valid else "QR_REJECTED"
    audit_outcome = "success" if qr_result.valid else "rejected"
    audit_reason = effective_reason.upper() if effective_reason else ("OK" if qr_result.valid else "REJECTED")

    details: dict[str, Any] = {
        "scan_event_id": scan_event_id,
        "volunteer_id": int(volunteer_id),
        "student_id": qr_result.student_id,
        "game_id": int(game_id),
        "token_kind": qr_result.token_kind,
        "token_status": qr_result.token_status,
        "scan_outcome": effective_outcome,
    }
    if qr_result.parsed_student_id is not None and qr_result.student_id is None:
        details["claimed_student_id"] = qr_result.parsed_student_id
    if extra_details:
        details.update(extra_details)

    record_audit_event(
        conn,
        request_id=request_id,
        actor_id=int(volunteer_id),
        actor_role=volunteer_role,
        action=audit_action,
        entity_type="qr_scan",
        entity_id=str(scan_event_id),
        outcome=audit_outcome,
        reason_code=audit_reason,
        ip_hash=ip_hash,
        details=details,
    )

    logger.info(
        json.dumps(
            {
                "event": "qr_scan_recorded",
                "request_id": request_id,
                "scan_event_id": scan_event_id,
                "volunteer_id": int(volunteer_id),
                "game_id": int(game_id),
                "token_kind": qr_result.token_kind,
                "token_status": qr_result.token_status,
                "outcome": effective_outcome,
            },
            default=str,
        )
    )
    return scan_event_id


def verify_qr_token_for_scan(
    conn: DBConnection,
    *,
    volunteer_id: int,
    game_id: int,
    qr_token: str,
    settings: Optional[Settings] = None,
    request_id: str = "",
    ip_hash: str = "",
    volunteer_role: str = "volunteer",
    allow_static: Optional[bool] = None,
    current_bucket: Optional[int] = None,
    lock_student: bool = False,
) -> QRResolutionResult:
    """Verify QR token and immediately record `qr_scan_events` + `audit_logs` in `conn`."""
    qr_result = resolve_and_verify_qr(
        conn,
        qr_token=qr_token,
        settings=settings,
        allow_static=allow_static,
        current_bucket=current_bucket,
        lock_student=lock_student,
    )
    record_qr_scan_and_audit(
        conn,
        volunteer_id=volunteer_id,
        game_id=game_id,
        qr_result=qr_result,
        request_id=request_id,
        ip_hash=ip_hash,
        volunteer_role=volunteer_role,
    )
    return qr_result
