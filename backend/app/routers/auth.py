"""Thin authentication, OTP, session rotation, and college registry router for Envision."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import secrets
import threading
from typing import Any, Optional, Sequence

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status

from ..cache import CacheService, PUBLIC_COLLEGES_CACHE_KEY
from ..config import Settings, is_serverless_runtime
from ..db import DBConnection, Database, DuplicateRecordError
from ..engine.session_store import SESSION_STORE
from ..middleware import ChallengeService
from ..services.audit_service import record_low_risk_audit_bg
from ..otp import OTPError, OTPService
from ..rate_limit import (
    BoundedTokenBucketShield,
    _is_ip_trusted,
    _is_render_runtime,
    _is_valid_ip,
    _parse_trusted_networks,
    _resolve_trusted_proxies_from_request,
    get_client_ip,
)
from ..schemas import (
    CCCodeOption,
    ChallengeResponse,
    CollegeOption,
    CollegesListResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    OTPRequest,
    OTPRequestResponse,
    OTPVerifyRequest,
    OTPVerifyResponse,
    RefreshResponse,
    StudentRegisterRequest,
    UserProfile,
)
from ..security import (
    AuthenticatedUser,
    create_access_token,
    create_session,
    enforce_not_audit_frozen,
    get_app_settings,
    get_current_user,
    get_db,
    get_optional_current_user,
    hash_password,
    hash_refresh_token,
    invalidate_session_cache,
    rotate_refresh_session,
    validate_college_email,
    verify_and_consume_totp,
    verify_password_and_rehash,
    verify_totp,
)
from ..seed import generate_qr_secret, generate_static_qr_code

try:
    from ..engine.fast_json import compute_weak_etag as _compute_weak_etag
except ImportError:
    _compute_weak_etag = None  # type: ignore[assignment]

logger = logging.getLogger("envision.auth")

REFRESH_COOKIE_NAME = "envision_refresh"
REFRESH_COOKIE_PATH = "/api"
OTP_TARGET_COOLDOWN_SECONDS = 60.0
_PUBLIC_COLLEGES_TTL_SECONDS = 60

_STATE_INIT_LOCK = threading.Lock()
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

router = APIRouter(tags=["Authentication"])
_v2_router = APIRouter(prefix="/api/auth", tags=["Authentication"])
_v1_router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


def _bool_param(conn: DBConnection, value: bool) -> Any:
    return bool(value) if conn.backend == "postgres" else (1 if value else 0)


def _true_literal(db: Database) -> str:
    return "TRUE" if db.is_postgres else "1"


def _weak_etag(payload_bytes: bytes) -> str:
    if _compute_weak_etag is not None:
        return _compute_weak_etag(payload_bytes)
    return f'W/"{hashlib.sha256(payload_bytes).hexdigest()[:16]}"'


def _etag_matches(if_none_match: Optional[str], current_etag: str) -> bool:
    if not if_none_match:
        return False
    target = current_etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == target:
            return True
    return False


def _invalidate_public_colleges_cache(request: Optional[Request]) -> None:
    if request is None:
        return
    cache = getattr(request.app.state, "cache", None)
    if cache is None:
        return
    if hasattr(cache, "invalidate_catalog_caches"):
        cache.invalidate_catalog_caches()
    elif hasattr(cache, "delete"):
        cache.delete(PUBLIC_COLLEGES_CACHE_KEY)


def _resolve_request_id(request: Request) -> str:
    state_id = getattr(request.state, "request_id", None)
    if state_id:
        return str(state_id)
    hdr = request.headers.get("x-request-id", "").strip()
    if hdr and _REQUEST_ID_RE.match(hdr):
        return hdr
    rid = f"req_{secrets.token_hex(8)}"
    request.state.request_id = rid
    return rid


def _hash_ip(ip: str) -> str:
    if not ip:
        return ""
    return hashlib.sha256(ip.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _is_https_request(request: Request, settings: Optional[Settings] = None) -> bool:
    if settings is not None and getattr(settings, "cookie_secure", None) is not None:
        return bool(settings.cookie_secure)

    if getattr(getattr(request, "url", None), "scheme", "") == "https":
        return True

    raw_proto = request.headers.get("x-forwarded-proto") or ""
    first_proto = raw_proto.split(",", 1)[0].strip().lower()
    if first_proto != "https":
        return False

    if is_serverless_runtime(settings) or _is_render_runtime():
        return True

    if settings is not None and bool(getattr(settings, "is_prod", False)):
        return True

    # Allow minimal test stubs without client/scope metadata while enforcing proxy trust on real requests.
    if settings is None and not hasattr(request, "client") and not hasattr(request, "scope"):
        return True

    proxies: Sequence[str] = (
        tuple(settings.trusted_proxies)
        if settings is not None
        else _resolve_trusted_proxies_from_request(request, None)
    )
    if not proxies:
        return False

    peer_raw = request.client.host if getattr(request, "client", None) else ""
    if not peer_raw and hasattr(request, "scope") and isinstance(request.scope, dict):
        client = request.scope.get("client")
        if client and len(client) >= 1:
            peer_raw = str(client[0] or "")
    peer_ip = _is_valid_ip(peer_raw)
    if peer_ip is None:
        return False

    trust_all, networks = _parse_trusted_networks(proxies)
    return _is_ip_trusted(peer_ip, trust_all, networks)


def _set_refresh_cookie(
    response: Response,
    refresh_token: str,
    request: Request,
    settings: Settings,
) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request, settings),
        max_age=int(settings.refresh_exp_hours) * 3600,
        path=REFRESH_COOKIE_PATH,
    )


def _clear_refresh_cookie(
    response: Response,
    request: Request,
    settings: Optional[Settings] = None,
) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request, settings),
        path=REFRESH_COOKIE_PATH,
    )


def _log_auth_event(level: int, event: str, request_id: str, **fields: Any) -> None:
    payload = {"event": event, "request_id": request_id, **fields}
    logger.log(level, json.dumps(payload, default=str))


def _write_audit_log(
    conn: DBConnection,
    *,
    request_id: str,
    actor_id: Optional[int],
    actor_role: str,
    action: str,
    entity_type: str,
    entity_id: Optional[str],
    outcome: str = "success",
    reason_code: str = "",
    ip_hash: str = "",
    details: Optional[dict[str, Any]] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (
            request_id, actor_id, actor_role, action, entity_type, entity_id,
            outcome, reason_code, ip_hash, details_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            request_id,
            actor_id,
            actor_role or "anonymous",
            action,
            entity_type,
            entity_id,
            outcome,
            reason_code,
            ip_hash,
            json.dumps(details or {}, separators=(",", ":"), default=str),
        ),
    )


def _write_audit_log_tx(db: Database, **kwargs: Any) -> None:
    with db.transaction() as conn:
        _write_audit_log(conn, **kwargs)


def get_challenge_service(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> ChallengeService:
    db = getattr(request.app.state, "db", None)
    svc = getattr(request.app.state, "challenge_service", None)
    if isinstance(svc, ChallengeService):
        if getattr(svc, "db", None) is None and db is not None:
            svc.db = db
        return svc
    with _STATE_INIT_LOCK:
        svc = getattr(request.app.state, "challenge_service", None)
        if not isinstance(svc, ChallengeService):
            svc = ChallengeService(settings=settings)
            request.app.state.challenge_service = svc
        if getattr(svc, "db", None) is None and db is not None:
            svc.db = db
    return svc


def get_otp_service(
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> OTPService:
    svc = getattr(request.app.state, "otp_service", None)
    if isinstance(svc, OTPService):
        return svc
    with _STATE_INIT_LOCK:
        svc = getattr(request.app.state, "otp_service", None)
        if not isinstance(svc, OTPService):
            svc = OTPService(db=db, settings=settings)
            request.app.state.otp_service = svc
    return svc


def get_auth_shield(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> BoundedTokenBucketShield:
    shield = getattr(request.app.state, "shield", None)
    if isinstance(shield, BoundedTokenBucketShield):
        return shield
    otp_shield = getattr(request.app.state, "otp_cooldown_shield", None)
    if isinstance(otp_shield, BoundedTokenBucketShield):
        return otp_shield
    with _STATE_INIT_LOCK:
        otp_shield = getattr(request.app.state, "otp_cooldown_shield", None)
        if not isinstance(otp_shield, BoundedTokenBucketShield):
            otp_shield = BoundedTokenBucketShield.from_settings(settings)
            request.app.state.otp_cooldown_shield = otp_shield
    return otp_shield


def _build_user_profile(row: dict[str, Any]) -> UserProfile:
    college_name = row.get("college_name") or row.get("custom_college_name")
    cc_code = row.get("college_cc_code") or row.get("custom_cc_name")
    return UserProfile(
        id=int(row["id"]),
        email=str(row["email"]),
        full_name=str(row["full_name"]),
        phone=str(row["phone"]) if row.get("phone") else None,
        role=str(row["role"]),  # type: ignore[arg-type]
        college_id=int(row["college_id"]) if row.get("college_id") is not None else None,
        college_name=str(college_name) if college_name else None,
        cc_code=str(cc_code) if cc_code else None,
        custom_college_name=str(row["custom_college_name"]) if row.get("custom_college_name") else None,
        custom_cc_name=str(row["custom_cc_name"]) if row.get("custom_cc_name") else None,
        is_active=bool(row["is_active"]),
        has_totp=bool(row.get("totp_secret")),
    )


def _validate_cc_code(conn: DBConnection, raw_cc_code: Optional[str]) -> Optional[str]:
    if raw_cc_code is None:
        return None
    cleaned = raw_cc_code.strip().upper()
    if not cleaned or cleaned == "OTHER":
        return None
    cc_row = conn.fetchone(
        "SELECT id, code, is_active FROM cc_codes WHERE UPPER(code) = ?",
        (cleaned,),
    )
    if cc_row is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_CC_CODE", "message": "Invalid CC code"},
        )
    if not bool(cc_row["is_active"]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INACTIVE_CC_CODE", "message": "Selected CC code is inactive"},
        )
    return str(cc_row["code"])


def _generate_custom_college_code(norm_name: str) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", norm_name.upper())[:6] or "CUST"
    return f"{prefix}-{secrets.token_hex(3).upper()}"


def _resolve_registration_college(
    conn: DBConnection,
    payload: StudentRegisterRequest,
) -> tuple[int, str, str, Optional[str], Optional[str], Optional[str]]:
    """Resolve canonical college_id or normalized 'Other' custom college + CC code."""
    validated_cc = _validate_cc_code(conn, payload.cc_code)
    custom_cc = payload.custom_cc_name.strip() if payload.custom_cc_name else None

    if payload.college_id is not None:
        college = conn.fetchone(
            "SELECT id, name, code, cc_code FROM colleges WHERE id = ?",
            (int(payload.college_id),),
        )
        if college is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "COLLEGE_NOT_FOUND", "message": "College not found"},
            )
        effective_cc = validated_cc or custom_cc or (str(college["cc_code"]) if college.get("cc_code") else None)
        return (
            int(college["id"]),
            str(college["name"]),
            str(college["code"]),
            effective_cc,
            None,
            custom_cc,
        )

    assert payload.custom_college_name is not None
    norm_college = " ".join(payload.custom_college_name.split())
    if len(norm_college) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_COLLEGE_NAME", "message": "Please enter a valid college name"},
        )

    existing = conn.fetchone(
        "SELECT id, name, code, cc_code FROM colleges WHERE LOWER(TRIM(name)) = LOWER(?)",
        (norm_college,),
    )
    if existing is not None:
        effective_cc = validated_cc or custom_cc or (str(existing["cc_code"]) if existing.get("cc_code") else None)
        return (
            int(existing["id"]),
            str(existing["name"]),
            str(existing["code"]),
            effective_cc,
            norm_college,
            custom_cc,
        )

    gen_code = _generate_custom_college_code(norm_college)
    stored_cc = validated_cc or custom_cc
    sp_factory = getattr(conn, "savepoint", None)
    try:
        with (sp_factory() if callable(sp_factory) else nullcontext()):
            new_id = conn.insert_and_get_id(
                """
                INSERT INTO colleges (name, code, cc_code, is_custom, approved)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    norm_college,
                    gen_code,
                    stored_cc,
                    _bool_param(conn, True),
                    _bool_param(conn, True),
                ),
            )
        return (new_id, norm_college, gen_code, stored_cc, norm_college, custom_cc)
    except DuplicateRecordError:
        existing_after_race = conn.fetchone(
            "SELECT id, name, code, cc_code FROM colleges WHERE LOWER(TRIM(name)) = LOWER(?)",
            (norm_college,),
        )
        if existing_after_race is None:
            raise
        effective_cc = (
            validated_cc
            or custom_cc
            or (str(existing_after_race["cc_code"]) if existing_after_race.get("cc_code") else None)
        )
        return (
            int(existing_after_race["id"]),
            str(existing_after_race["name"]),
            str(existing_after_race["code"]),
            effective_cc,
            norm_college,
            custom_cc,
        )


@_v2_router.get("/challenge", response_model=ChallengeResponse)
@_v1_router.get("/challenge", response_model=ChallengeResponse)
def get_auth_challenge(
    challenge_svc: ChallengeService = Depends(get_challenge_service),
) -> ChallengeResponse:
    """Issue a stateless SHA-256 PoW challenge and Turnstile configuration."""
    data = challenge_svc.issue_pow_challenge()
    return ChallengeResponse(
        challenge_id=str(data["challenge_id"]),
        prefix=str(data["prefix"]),
        difficulty=int(data["difficulty"]),
        expires_at=int(data["expires_at"]),
        signature=str(data["signature"]),
        challenge_token=str(data["challenge_token"]),
        turnstile_site_key=str(data.get("turnstile_site_key") or ""),
    )


@_v2_router.post("/request-otp", response_model=OTPRequestResponse, status_code=status.HTTP_202_ACCEPTED)
@_v1_router.post("/request-otp", response_model=OTPRequestResponse, status_code=status.HTTP_202_ACCEPTED)
def request_otp(
    request: Request,
    payload: OTPRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    challenge_svc: ChallengeService = Depends(get_challenge_service),
    otp_svc: OTPService = Depends(get_otp_service),
    shield: BoundedTokenBucketShield = Depends(get_auth_shield),
) -> OTPRequestResponse:
    """Issue a 6-digit OTP via Telegram, Multi-SMTP pool, or dev console."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)

    if payload.purpose == "register":
        enforce_not_audit_frozen(
            db,
            actor_id=None,
            actor_role="anonymous",
            request_id=request_id,
            ip_hash=ip_hash,
            endpoint=request.url.path,
            method=request.method,
        )

    challenge_svc.verify_turnstile_or_pow(
        challenge_token=payload.challenge_token,
        pow_nonce=payload.pow_nonce,
        remote_ip=client_ip,
        raise_on_failure=True,
    )

    if payload.channel == "email":
        norm_target = validate_college_email(payload.target, settings=settings)
    else:
        norm_target = payload.target.strip().lower()

    cooldown_decision = shield.check_target_cooldown(
        f"otp:{payload.purpose}:{norm_target}",
        cooldown_seconds=OTP_TARGET_COOLDOWN_SECONDS,
        consume=True,
    )
    if not cooldown_decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "RATE_LIMITED",
                "message": "OTP already requested recently for this target. Please retry shortly.",
            },
            headers={"Retry-After": str(cooldown_decision.retry_after)},
        )

    try:
        issued = otp_svc.request_otp(
            norm_target,
            payload.channel,
            payload.purpose,
            request_id=request_id,
        )
    except OTPError as exc:
        _write_audit_log_tx(
            db,
            request_id=request_id,
            actor_id=None,
            actor_role="anonymous",
            action="OTP_REQUEST_FAILED",
            entity_type="otp_challenge",
            entity_id=None,
            outcome="failure",
            reason_code=exc.code,
            ip_hash=ip_hash,
            details={"channel": payload.channel, "purpose": payload.purpose},
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    _write_audit_log_tx(
        db,
        request_id=request_id,
        actor_id=None,
        actor_role="anonymous",
        action="OTP_REQUESTED",
        entity_type="otp_challenge",
        entity_id=str(issued.challenge_id),
        outcome="success",
        ip_hash=ip_hash,
        details={"channel": issued.channel, "purpose": payload.purpose},
    )
    return OTPRequestResponse(
        sent=True,
        channel=issued.channel,  # type: ignore[arg-type]
        expires_in_s=issued.expires_in_s,
    )


@_v2_router.post("/verify-otp", response_model=OTPVerifyResponse)
@_v1_router.post("/verify-otp", response_model=OTPVerifyResponse)
def verify_otp(
    request: Request,
    payload: OTPVerifyRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    otp_svc: OTPService = Depends(get_otp_service),
) -> OTPVerifyResponse:
    """Verify a 6-digit OTP atomically and return a single-use signed verification token."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)

    try:
        token = otp_svc.verify_otp(
            payload.target,
            payload.purpose,
            payload.code,
            request_id=request_id,
        )
    except OTPError as exc:
        _write_audit_log_tx(
            db,
            request_id=request_id,
            actor_id=None,
            actor_role="anonymous",
            action="OTP_VERIFY_FAILED",
            entity_type="otp_challenge",
            entity_id=None,
            outcome="failure",
            reason_code=exc.code,
            ip_hash=ip_hash,
            details={"purpose": payload.purpose},
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    _write_audit_log_tx(
        db,
        request_id=request_id,
        actor_id=None,
        actor_role="anonymous",
        action="OTP_VERIFIED",
        entity_type="otp_challenge",
        entity_id=None,
        outcome="success",
        ip_hash=ip_hash,
        details={"purpose": payload.purpose},
    )
    return OTPVerifyResponse(verified=True, verification_token=token)


@_v2_router.post("/register", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
@_v1_router.post("/register", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
def register_student(
    request: Request,
    response: Response,
    payload: StudentRegisterRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    challenge_svc: ChallengeService = Depends(get_challenge_service),
    otp_svc: OTPService = Depends(get_otp_service),
) -> LoginResponse:
    """Register a student with canonical or 'Other' college/CC, session cookie, and audit log."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)
    user_agent = request.headers.get("user-agent", "")

    enforce_not_audit_frozen(
        db,
        actor_id=None,
        actor_role="anonymous",
        request_id=request_id,
        ip_hash=ip_hash,
        endpoint=request.url.path,
        method=request.method,
    )

    challenge_svc.verify_turnstile_or_pow(
        challenge_token=payload.challenge_token,
        pow_nonce=payload.pow_nonce,
        remote_ip=client_ip,
        raise_on_failure=True,
    )

    email = validate_college_email(payload.email, settings=settings)
    pw_hash = hash_password(payload.password)

    with db.transaction() as conn:
        if settings.require_otp_on_register and not (payload.otp_verification_token or "").strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "OTP_REQUIRED",
                    "message": "OTP verification token is required for registration",
                },
            )
        if payload.otp_verification_token:
            try:
                otp_svc.verify_and_consume_verification_token(
                    payload.otp_verification_token,
                    expected_target=email,
                    expected_purpose="register",
                    conn=conn,
                )
            except OTPError as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail={"code": exc.code, "message": exc.message},
                ) from exc

        (
            college_id,
            college_name,
            college_code,
            effective_cc,
            custom_college_name,
            custom_cc_name,
        ) = _resolve_registration_college(conn, payload)

        qr_secret = generate_qr_secret()
        static_qr_code = generate_static_qr_code(college_code)

        try:
            user_id = conn.insert_and_get_id(
                """
                INSERT INTO users (
                    email, full_name, phone, password_hash, role, college_id,
                    custom_college_name, custom_cc_name, qr_secret, static_qr_code, is_active
                ) VALUES (?, ?, ?, ?, 'student', ?, ?, ?, ?, ?, ?)
                """,
                (
                    email,
                    payload.full_name.strip(),
                    payload.phone,
                    pw_hash,
                    college_id,
                    custom_college_name,
                    custom_cc_name or (effective_cc if (payload.cc_code and payload.cc_code.strip()) else None),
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

        session = create_session(
            conn,
            user_id,
            settings,
            ip_address=client_ip,
            user_agent=user_agent,
        )
        _write_audit_log(
            conn,
            request_id=request_id,
            actor_id=user_id,
            actor_role="student",
            action="USER_REGISTERED",
            entity_type="user",
            entity_id=str(user_id),
            outcome="success",
            ip_hash=ip_hash,
            details={
                "college_id": college_id,
                "is_custom_college": bool(custom_college_name),
                "otp_verified": bool(payload.otp_verification_token),
            },
        )

    if custom_college_name:
        _invalidate_public_colleges_cache(request)
    SESSION_STORE.clear_email_absent(email)

    access_token = create_access_token(
        user_id=user_id,
        role="student",
        email=email,
        settings=settings,
        sid=session.session_id,
    )
    _set_refresh_cookie(response, session.refresh_token, request, settings)
    _log_auth_event(
        logging.INFO,
        "user_registered",
        request_id=request_id,
        user_id=user_id,
        college_id=college_id,
    )
    return LoginResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=int(settings.jwt_access_exp_minutes) * 60,
        user=UserProfile(
            id=user_id,
            email=email,
            full_name=payload.full_name.strip(),
            phone=payload.phone,
            role="student",
            college_id=college_id,
            college_name=college_name,
            cc_code=effective_cc,
            custom_college_name=custom_college_name,
            custom_cc_name=custom_cc_name,
            is_active=True,
            has_totp=False,
        ),
    )


@_v2_router.post("/login", response_model=LoginResponse)
@_v1_router.post("/login", response_model=LoginResponse)
def login(
    request: Request,
    response: Response,
    payload: LoginRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    challenge_svc: ChallengeService = Depends(get_challenge_service),
) -> LoginResponse:
    """Authenticate user with Argon2id + rehash, optional TOTP, DB session, and refresh cookie."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)
    user_agent = request.headers.get("user-agent", "")

    challenge_svc.verify_turnstile_or_pow(
        challenge_token=payload.challenge_token,
        pow_nonce=payload.pow_nonce,
        remote_ip=client_ip,
        raise_on_failure=True,
    )

    email = validate_college_email(payload.email, settings=settings, block_personal_emails=False)
    request.state.rate_limit_subject = email

    if SESSION_STORE.is_email_absent(email):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "Invalid email or password"},
        )

    with db.connection() as conn:
        user = conn.fetchone(
            """
            SELECT u.id, u.email, u.full_name, u.phone, u.password_hash, u.role,
                   u.college_id, u.custom_college_name, u.custom_cc_name,
                   u.totp_secret, u.is_active,
                   c.name AS college_name, c.cc_code AS college_cc_code
            FROM users u
            LEFT JOIN colleges c ON c.id = u.college_id
            WHERE LOWER(u.email) = LOWER(?)
            """,
            (email,),
        )

    if user is None:
        SESSION_STORE.mark_email_absent(email)

    pw_ok = False
    new_password_hash: Optional[str] = None
    if user is not None and bool(user["is_active"]):
        pw_ok, new_password_hash = verify_password_and_rehash(
            payload.password,
            str(user["password_hash"]),
        )

    if user is None or not bool(user["is_active"]) or not pw_ok:
        reason = "USER_INACTIVE" if (user is not None and not bool(user["is_active"])) else "INVALID_CREDENTIALS"
        _write_audit_log_tx(
            db,
            request_id=request_id,
            actor_id=int(user["id"]) if user is not None else None,
            actor_role=str(user["role"]) if user is not None else "anonymous",
            action="LOGIN_FAILED",
            entity_type="session",
            entity_id=None,
            outcome="failure",
            reason_code=reason,
            ip_hash=ip_hash,
            details={"email_hash": hashlib.sha256(email.encode("utf-8")).hexdigest()[:16]},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "Invalid email or password"},
        )

    user_id = int(user["id"])
    user_role = str(user["role"])
    totp_secret = str(user["totp_secret"] or "").strip()
    if totp_secret and not payload.totp_code:
        _write_audit_log_tx(
            db,
            request_id=request_id,
            actor_id=user_id,
            actor_role=user_role,
            action="LOGIN_FAILED",
            entity_type="session",
            entity_id=None,
            outcome="failure",
            reason_code="TOTP_REQUIRED",
            ip_hash=ip_hash,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOTP_REQUIRED", "message": "Two-factor authentication code is required"},
        )

    totp_failed = False
    session = None
    with db.transaction() as conn:
        if totp_secret and not verify_and_consume_totp(conn, user_id, totp_secret, payload.totp_code or ""):
            _write_audit_log(
                conn,
                request_id=request_id,
                actor_id=user_id,
                actor_role=user_role,
                action="LOGIN_FAILED",
                entity_type="session",
                entity_id=None,
                outcome="failure",
                reason_code="INVALID_TOTP",
                ip_hash=ip_hash,
            )
            totp_failed = True
        else:
            if new_password_hash is not None:
                conn.execute(
                    "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                    (new_password_hash, datetime.now(timezone.utc).isoformat(), user_id),
                )
            session = create_session(
                conn,
                user_id,
                settings,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            _write_audit_log(
                conn,
                request_id=request_id,
                actor_id=user_id,
                actor_role=user_role,
                action="LOGIN_SUCCESS",
                entity_type="session",
                entity_id=session.session_id,
                outcome="success",
                ip_hash=ip_hash,
            )

    if totp_failed:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOTP", "message": "Invalid two-factor authentication code"},
        )
    assert session is not None
    if new_password_hash is not None:
        _log_auth_event(logging.INFO, "password_rehash_upgraded", request_id=request_id, user_id=user_id)

    access_token = create_access_token(
        user_id=user_id,
        role=user_role,
        email=str(user["email"]),
        settings=settings,
        sid=session.session_id,
    )
    _set_refresh_cookie(response, session.refresh_token, request, settings)
    _log_auth_event(
        logging.INFO,
        "login_success",
        request_id=request_id,
        user_id=user_id,
        role=user_role,
        session_id=session.session_id,
    )
    return LoginResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=int(settings.jwt_access_exp_minutes) * 60,
        user=_build_user_profile(user),
    )


@_v2_router.post("/refresh", response_model=RefreshResponse)
@_v1_router.post("/refresh", response_model=RefreshResponse)
def refresh_session(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> RefreshResponse:
    """Atomically rotate the refresh session cookie and mint a fresh 15-min JWT."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)
    user_agent = request.headers.get("user-agent", "")

    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    if not raw_refresh:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_REFRESH_TOKEN", "message": "Refresh token cookie is required"},
        )

    refresh_digest = hashlib.sha256(raw_refresh.encode("utf-8", "ignore")).hexdigest()
    if SESSION_STORE.is_refresh_invalid(refresh_digest):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_REFRESH_TOKEN", "message": "Invalid refresh token"},
        )

    try:
        rotated = rotate_refresh_session(
            db,
            raw_refresh,
            settings,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            SESSION_STORE.mark_refresh_invalid(refresh_digest)
        raise

    if rotated.refresh_token:
        _set_refresh_cookie(response, rotated.refresh_token, request=request, settings=settings)

    audit_kwargs = dict(
        request_id=request_id,
        actor_id=rotated.user.id,
        actor_role=rotated.user.role,
        action="TOKEN_REFRESHED",
        entity_type="session",
        entity_id=rotated.session_id,
        outcome="success",
        ip_hash=ip_hash,
        details={"previous_session_id": rotated.previous_session_id},
    )
    if background_tasks is not None:
        background_tasks.add_task(record_low_risk_audit_bg, db, **audit_kwargs)
    else:
        _write_audit_log_tx(db, **audit_kwargs)

    return RefreshResponse(
        access_token=rotated.access_token,
        token_type="bearer",
        expires_in=int(settings.jwt_access_exp_minutes) * 60,
    )


@_v2_router.post("/logout", response_model=LogoutResponse)
@_v1_router.post("/logout", response_model=LogoutResponse)
def logout(
    request: Request,
    response: Response,
    user: Optional[AuthenticatedUser] = Depends(get_optional_current_user),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LogoutResponse:
    """Immediately revoke active session(s), clear refresh cookie, and write SIGN_OUT audit log."""
    request_id = _resolve_request_id(request)
    client_ip = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    ip_hash = _hash_ip(client_ip)

    actor_id: Optional[int] = user.id if user is not None else None
    actor_role: str = user.role if user is not None else "anonymous"
    revoked_entity_id: Optional[str] = user.session_id if (user is not None and user.session_id) else None
    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME, "").strip()
    sids_to_invalidate: list[str] = []

    with db.transaction() as conn:
        now_iso = datetime.now(timezone.utc).isoformat()
        if revoked_entity_id:
            conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now_iso, revoked_entity_id),
            )
            sids_to_invalidate.append(revoked_entity_id)

        if raw_refresh:
            token_hash = hash_refresh_token(raw_refresh)
            row = conn.fetchone(
                """
                SELECT s.id AS session_id, s.user_id, s.revoked_at, u.role AS user_role
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.refresh_token_hash = ?
                """,
                (token_hash,),
            )
            if row is not None:
                refresh_sid = str(row["session_id"])
                if actor_id is None:
                    actor_id = int(row["user_id"])
                    actor_role = str(row["user_role"] or "anonymous")
                if revoked_entity_id is None:
                    revoked_entity_id = refresh_sid
                if row["revoked_at"] is None:
                    conn.execute(
                        "UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                        (now_iso, refresh_sid),
                    )
                sids_to_invalidate.append(refresh_sid)

        _write_audit_log(
            conn,
            request_id=request_id,
            actor_id=actor_id,
            actor_role=actor_role,
            action="SIGN_OUT",
            entity_type="session",
            entity_id=revoked_entity_id,
            outcome="success",
            ip_hash=ip_hash,
        )

    for sid in dict.fromkeys(sids_to_invalidate):
        invalidate_session_cache(sid, mark_revoked=True)

    _clear_refresh_cookie(response, request, settings)
    _log_auth_event(
        logging.INFO,
        "sign_out",
        request_id=request_id,
        user_id=actor_id,
        session_id=revoked_entity_id or "",
    )
    return LogoutResponse(signed_out=True)


@_v2_router.get("/me", response_model=UserProfile)
@_v1_router.get("/me", response_model=UserProfile)
def me(user: AuthenticatedUser = Depends(get_current_user)) -> UserProfile:
    """Return live-DB-verified profile for the currently authenticated user."""
    return UserProfile(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        phone=user.phone,
        role=user.role,  # type: ignore[arg-type]
        college_id=user.college_id,
        college_name=user.college_name,
        cc_code=user.cc_code,
        custom_college_name=user.custom_college_name,
        custom_cc_name=user.custom_cc_name,
        is_active=user.is_active,
        has_totp=user.has_totp,
    )


@_v2_router.get("/colleges", response_model=CollegesListResponse)
@_v1_router.get("/colleges", response_model=CollegesListResponse)
def list_colleges(
    request: Request = None,  # type: ignore[assignment]
    db: Database = Depends(get_db),
) -> Any:
    """Return approved colleges and active CC codes for registration dropdowns."""
    def _load_colleges_json() -> str:
        true_lit = _true_literal(db)
        with db.connection() as conn:
            college_rows = conn.fetchall(
                f"""
                SELECT id, name, code, cc_code, is_custom
                FROM colleges
                WHERE approved = {true_lit}
                ORDER BY is_custom ASC, name ASC
                """
            )
            cc_rows = conn.fetchall(
                f"""
                SELECT id, code, college_name, is_active
                FROM cc_codes
                WHERE is_active = {true_lit}
                ORDER BY code ASC
                """
            )
        fresh_payload = CollegesListResponse(
            colleges=[
                CollegeOption(
                    id=int(r["id"]),
                    name=str(r["name"]),
                    code=str(r["code"]),
                    cc_code=str(r["cc_code"]) if r.get("cc_code") else None,
                    is_custom=bool(r["is_custom"]),
                )
                for r in college_rows
            ],
            cc_codes=[
                CCCodeOption(
                    id=int(r["id"]),
                    code=str(r["code"]),
                    college_name=str(r.get("college_name") or ""),
                    is_active=bool(r["is_active"]),
                )
                for r in cc_rows
            ],
        )
        return fresh_payload.model_dump_json()

    cache = getattr(request.app.state, "cache", None) if request is not None else None
    payload_json: Optional[str] = None
    if cache is not None and isinstance(cache, CacheService) and hasattr(cache, "get_or_load_str"):
        payload_json = cache.get_or_load_str(
            PUBLIC_COLLEGES_CACHE_KEY,
            _load_colleges_json,
            ttl_seconds=_PUBLIC_COLLEGES_TTL_SECONDS,
            l1_ttl_seconds=15.0,
            swr_seconds=30.0,
        )
    elif cache is not None and hasattr(cache, "get_str"):
        cached_json = cache.get_str(PUBLIC_COLLEGES_CACHE_KEY)
        if cached_json is not None:
            payload_json = cached_json
        else:
            payload_json = _load_colleges_json()
            if hasattr(cache, "set_str"):
                cache.set_str(PUBLIC_COLLEGES_CACHE_KEY, payload_json, ttl_seconds=_PUBLIC_COLLEGES_TTL_SECONDS)
    else:
        payload_json = _load_colleges_json()

    if request is None:
        return CollegesListResponse.model_validate_json(payload_json)

    payload_bytes = payload_json.encode("utf-8")
    etag = _weak_etag(payload_bytes)
    cache_headers = {
        "ETag": etag,
        "Cache-Control": "public, max-age=60, s-maxage=300, stale-while-revalidate=86400",
    }
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
    return Response(content=payload_bytes, media_type="application/json", headers=cache_headers)


router.include_router(_v2_router)
router.include_router(_v1_router)
