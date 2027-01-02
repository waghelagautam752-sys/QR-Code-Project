"""Authentication, Argon2id hashing, strict HS256 JWT, revocable sessions, TOTP, and HMAC QR."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
import threading
import time
from typing import Any, Callable, Iterator, Literal, Optional, Union
from urllib.parse import quote, urlencode

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .cache import BoundedTTLCache
from .config import Settings, get_settings, is_serverless_runtime
from .db import DBConnection, Database
from .engine.session_store import SESSION_STORE
from .engine.timing import time_phase
from .rate_limit import get_client_ip

logger = logging.getLogger("envision.security")

# Explicit Argon2id password hasher (supports rehash checks on login)
_ph = PasswordHasher(type=Type.ID)
_PEPPER_PREFIX = "pep1:"
# OWASP minimum Argon2id settings: 19 MiB (19456 KiB), time_cost=2, parallelism=1
_fast_peppered_ph = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, type=Type.ID)
_bearer = HTTPBearer(auto_error=False)

# Bounded LRU+TTL session caches (max_entries=5000, ttl=5s for active lookups)
_SESSION_CACHE_MAX_ENTRIES = 5000
_SESSION_CACHE_TTL_SECONDS = 5.0
_REVOKED_CACHE_TTL_SECONDS = 60.0
_USER_INVALIDATION_TTL_SECONDS = 10.0

_ACTIVE_SESSION_CACHE = BoundedTTLCache(
    max_entries=_SESSION_CACHE_MAX_ENTRIES,
    default_ttl=_SESSION_CACHE_TTL_SECONDS,
)
_REVOKED_SESSION_CACHE = BoundedTTLCache(
    max_entries=_SESSION_CACHE_MAX_ENTRIES,
    default_ttl=_REVOKED_CACHE_TTL_SECONDS,
)
_USER_INVALIDATED_AT_CACHE = BoundedTTLCache(
    max_entries=_SESSION_CACHE_MAX_ENTRIES,
    default_ttl=_USER_INVALIDATION_TTL_SECONDS,
)
_CACHE_GEN_LOCK = threading.Lock()
_CACHE_GEN_SEQ = 0


def _next_cache_gen() -> int:
    global _CACHE_GEN_SEQ
    with _CACHE_GEN_LOCK:
        _CACHE_GEN_SEQ += 1
        return _CACHE_GEN_SEQ

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_QR_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

PERSONAL_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "yahoo.in",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "icloud.com",
        "me.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
    }
)


def _log_security_event(level: int, event: str, request_id: str = "", **fields: Any) -> None:
    """Emit structured JSON security log without leaking secrets, tokens, or hashes."""
    payload = {"event": event, "request_id": request_id, **fields}
    logger.log(level, json.dumps(payload, default=str))


def _resolve_request_id(request: Optional[Request] = None) -> str:
    if request is not None:
        state_id = getattr(request.state, "request_id", None)
        if state_id:
            return str(state_id)
        hdr = request.headers.get("x-request-id", "").strip()
        if hdr and _REQUEST_ID_RE.match(hdr):
            return hdr
    return f"req_{secrets.token_hex(8)}"


def _hash_ip(ip: str) -> str:
    if not ip:
        return ""
    return hashlib.sha256(ip.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    if not isinstance(data, str) or not data:
        raise ValueError("Empty base64url segment")
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


@contextmanager
def _with_conn(db_or_conn: Union[Database, DBConnection]) -> Iterator[DBConnection]:
    if isinstance(db_or_conn, DBConnection):
        yield db_or_conn
    else:
        with db_or_conn.connection() as conn:
            yield conn


@contextmanager
def _with_tx(db_or_conn: Union[Database, DBConnection]) -> Iterator[DBConnection]:
    if isinstance(db_or_conn, DBConnection):
        yield db_or_conn
    else:
        with db_or_conn.transaction() as conn:
            yield conn


# ---------------------------------------------------------------------------
# Email Validation & Personal-Domain Policy
# ---------------------------------------------------------------------------
def is_personal_email_domain(email_or_domain: str) -> bool:
    """Return True if the email or domain belongs to a known personal webmail provider."""
    clean = str(email_or_domain).strip().lower()
    domain = clean.split("@", 1)[1] if "@" in clean else clean
    return domain in PERSONAL_EMAIL_DOMAINS


def _should_block_personal_emails(
    settings: Optional[Settings],
    override: Optional[bool],
) -> bool:
    if override is not None:
        return bool(override)
    if settings is not None and hasattr(settings, "block_personal_emails"):
        return bool(getattr(settings, "block_personal_emails"))
    raw = os.getenv("BLOCK_PERSONAL_EMAILS", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def validate_college_email(
    email: str,
    *,
    settings: Optional[Settings] = None,
    block_personal_emails: Optional[bool] = None,
) -> str:
    """Normalize and validate an email address; optionally block personal domains by policy."""
    if not isinstance(email, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_EMAIL", "message": "Please enter a valid email address"},
        )
    clean = email.strip().lower()
    if len(clean) > 255 or not _EMAIL_RE.match(clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_EMAIL", "message": "Please enter a valid email address"},
        )
    if _should_block_personal_emails(settings, block_personal_emails) and is_personal_email_domain(clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "PERSONAL_EMAIL_NOT_ALLOWED",
                "message": "Please use your official college or institutional email address",
            },
        )
    return clean


# ---------------------------------------------------------------------------
# Argon2id Password Hashing & Login Rehash Upgrade
# ---------------------------------------------------------------------------
def _resolve_password_pepper(pepper: Optional[str] = None) -> str:
    if pepper is not None:
        return pepper.strip()
    env_pepper = os.getenv("PASSWORD_PEPPER", "").strip()
    if env_pepper:
        return env_pepper
    if not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            return (get_settings().password_pepper or "").strip()
        except Exception:
            return ""
    return ""


def _apply_pepper(password: str, pepper: str) -> str:
    return hmac.new(pepper.encode("utf-8"), password.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_password(password: str, *, pepper: Optional[str] = None) -> str:
    """Hash a plaintext password with Argon2id (OWASP 19 MiB peppered mode when configured)."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    active_pepper = _resolve_password_pepper(pepper)
    with time_phase("pw"):
        if active_pepper:
            return f"{_PEPPER_PREFIX}{_fast_peppered_ph.hash(_apply_pepper(password, active_pepper))}"
        return _ph.hash(password)


def check_needs_rehash(password_hash: str, *, pepper: Optional[str] = None) -> bool:
    """Return True if an Argon2 hash uses outdated parameters or should upgrade to peppered mode."""
    if not isinstance(password_hash, str):
        return False
    active_pepper = _resolve_password_pepper(pepper)
    if password_hash.startswith(_PEPPER_PREFIX):
        if not active_pepper:
            return False
        raw = password_hash[len(_PEPPER_PREFIX) :]
        try:
            return bool(_fast_peppered_ph.check_needs_rehash(raw))
        except InvalidHashError:
            return False
    if password_hash.startswith("$argon2"):
        if active_pepper:
            return True
        try:
            return bool(_ph.check_needs_rehash(password_hash))
        except InvalidHashError:
            return False
    return False


def verify_password(password: str, password_hash: str, *, pepper: Optional[str] = None) -> bool:
    """Verify plaintext password against Argon2id hash with safe corrupt-hash handling."""
    if not isinstance(password, str) or not password or not isinstance(password_hash, str) or not password_hash:
        return False
    try:
        with time_phase("pw"):
            if password_hash.startswith(_PEPPER_PREFIX):
                active_pepper = _resolve_password_pepper(pepper)
                if not active_pepper:
                    return False
                raw = password_hash[len(_PEPPER_PREFIX) :]
                return bool(_fast_peppered_ph.verify(raw, _apply_pepper(password, active_pepper)))
            return bool(_ph.verify(password_hash, password))
    except VerifyMismatchError:
        return False
    except (InvalidHashError, VerificationError) as exc:
        _log_security_event(
            logging.WARNING,
            "corrupt_password_hash",
            error_type=type(exc).__name__,
        )
        return False
    except Exception as exc:
        _log_security_event(
            logging.WARNING,
            "password_verify_unexpected_error",
            error_type=type(exc).__name__,
        )
        return False


def verify_password_and_rehash(
    password: str,
    password_hash: str,
    *,
    pepper: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Verify password and return `(True, new_hash)` when `check_needs_rehash` triggers."""
    if not verify_password(password, password_hash, pepper=pepper):
        return False, None
    if check_needs_rehash(password_hash, pepper=pepper):
        return True, hash_password(password, pepper=pepper)
    return True, None


def verify_and_upgrade_user_password(
    db_or_conn: Union[Database, DBConnection],
    user_id: int,
    password: str,
    password_hash: str,
    *,
    pepper: Optional[str] = None,
) -> bool:
    """Verify password and transparently upgrade `users.password_hash` if rehash is needed."""
    ok, new_hash = verify_password_and_rehash(password, password_hash, pepper=pepper)
    if not ok:
        return False
    if new_hash is not None:
        now_iso = _utc_now().isoformat()
        with _with_tx(db_or_conn) as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (new_hash, now_iso, int(user_id)),
            )
        _log_security_event(logging.INFO, "password_rehash_upgraded", user_id=int(user_id))
    return True


# ---------------------------------------------------------------------------
# Strict HS256 JWT (15-min TTL, alg/typ validation, sub/role/sid/jti/iat/exp)
# ---------------------------------------------------------------------------
def create_access_token(
    user_id: int,
    role: str,
    email: str = "",
    settings: Optional[Settings] = None,
    *,
    sid: Optional[str] = None,
    jti: Optional[str] = None,
    ttl_minutes: Optional[int] = None,
) -> str:
    """Mint a strict HS256 JWT carrying `sub`, `role`, `sid`, `jti`, `iat`, and `exp`."""
    cfg = settings or get_settings()
    if cfg.jwt_algorithm != "HS256":
        raise ValueError(f"Unsupported JWT algorithm: {cfg.jwt_algorithm!r}")

    now = int(time.time())
    exp_minutes = int(ttl_minutes) if ttl_minutes is not None else int(cfg.jwt_access_exp_minutes)
    if exp_minutes < 1:
        raise ValueError("Access token TTL must be >= 1 minute")

    token_jti = jti or secrets.token_urlsafe(16)
    token_sid = sid if sid is not None else ""
    header = {"alg": "HS256", "typ": "JWT"}
    payload: dict[str, Any] = {
        "sub": str(int(user_id)),
        "role": str(role),
        "sid": str(token_sid),
        "jti": str(token_jti),
        "iat": now,
        "exp": now + exp_minutes * 60,
    }
    if email:
        payload["email"] = str(email)

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(cfg.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def decode_access_token(token: str, settings: Optional[Settings] = None) -> dict[str, Any]:
    """Decode and strictly verify an HS256 JWT (`alg == "HS256"`, `typ == "JWT"`, sig, claims, exp)."""
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Missing token")
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        raise ValueError("Invalid token format")

    cfg = settings or get_settings()
    header_b64, payload_b64, sig_b64 = parts

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Malformed token header") from exc

    if not isinstance(header, dict):
        raise ValueError("Malformed token header")
    if header.get("alg") != "HS256" or header.get("typ") != "JWT":
        raise ValueError("Unsupported JWT header alg/typ")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(cfg.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ValueError("Malformed token signature") from exc

    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid token signature")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Malformed token payload") from exc

    if not isinstance(payload, dict):
        raise ValueError("Malformed token payload")

    sub = payload.get("sub")
    role = payload.get("role")
    jti = payload.get("jti")
    iat = payload.get("iat")
    exp = payload.get("exp")

    if not isinstance(sub, str) or not sub.strip():
        raise ValueError("Missing token subject")
    if not isinstance(role, str) or not role.strip():
        raise ValueError("Missing token role")
    if not isinstance(jti, str) or not jti.strip():
        raise ValueError("Missing token jti")
    if isinstance(iat, bool) or not isinstance(iat, int):
        raise ValueError("Invalid token iat")
    if isinstance(exp, bool) or not isinstance(exp, int):
        raise ValueError("Invalid token exp")
    if exp <= int(time.time()):
        raise ValueError("Token expired")

    return payload


# ---------------------------------------------------------------------------
# Authenticated User & DB-Backed Revocable Sessions + Bounded LRU Cache
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified, live-DB-backed authenticated user bound to an active session."""

    id: int
    email: str
    full_name: str
    role: str
    college_id: Optional[int]
    college_name: Optional[str]
    phone: Optional[str] = None
    session_id: str = ""
    cc_code: Optional[str] = None
    custom_college_name: Optional[str] = None
    custom_cc_name: Optional[str] = None
    static_qr_code: Optional[str] = None
    qr_secret: Optional[str] = field(default=None, repr=False)
    totp_secret: Optional[str] = field(default=None, repr=False)
    is_active: bool = True
    _has_totp: Optional[bool] = field(default=None, repr=False)

    @property
    def has_totp(self) -> bool:
        if self._has_totp is not None:
            return bool(self._has_totp)
        return bool(self.totp_secret)

    @property
    def qr_token(self) -> Optional[str]:
        """Backward-compatible property exposing static_qr_code when present."""
        return self.static_qr_code


@dataclass(frozen=True)
class SessionCreated:
    """Result of creating a DB-backed revocable session."""

    session_id: str
    user_id: int
    refresh_token: str = field(repr=False)
    expires_at: str


@dataclass(frozen=True)
class SessionRotated:
    """Result of atomically rotating a refresh session."""

    session_id: str
    previous_session_id: str
    user: AuthenticatedUser
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: str


@dataclass(frozen=True)
class _CachedSessionEntry:
    user: AuthenticatedUser
    cached_gen: int
    session_expires_epoch: float


def hash_refresh_token(refresh_token: str) -> str:
    """Return SHA-256 hex digest of a raw refresh token for DB storage."""
    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()


def invalidate_session_cache(session_id: str, *, mark_revoked: bool = True) -> None:
    """Immediately evict `session_id` from active cache and optionally negative-cache revocation."""
    if not session_id:
        return
    _ACTIVE_SESSION_CACHE.delete(session_id)
    if mark_revoked:
        _REVOKED_SESSION_CACHE.set(session_id, True, ttl_seconds=_REVOKED_CACHE_TTL_SECONDS)
        SESSION_STORE.mark_session_revoked(session_id)


def invalidate_user_auth_cache(user_id: int) -> None:
    """Immediately invalidate all cached sessions for `user_id` (e.g., on deactivation)."""
    uid = int(user_id)
    _USER_INVALIDATED_AT_CACHE.set(
        str(uid),
        _next_cache_gen(),
        ttl_seconds=_USER_INVALIDATION_TTL_SECONDS,
    )
    SESSION_STORE.bump_user_epoch(uid)


def clear_session_caches() -> None:
    """Clear bounded session caches (primarily for deterministic testing)."""
    _ACTIVE_SESSION_CACHE.clear()
    _REVOKED_SESSION_CACHE.clear()
    _USER_INVALIDATED_AT_CACHE.clear()


def _serialize_cached_session(user: AuthenticatedUser, session_expires_epoch: float) -> dict[str, Any]:
    return {
        "id": int(user.id),
        "email": str(user.email),
        "full_name": str(user.full_name),
        "phone": str(user.phone) if user.phone else None,
        "role": str(user.role),
        "college_id": int(user.college_id) if user.college_id is not None else None,
        "college_name": str(user.college_name) if user.college_name else None,
        "session_id": str(user.session_id),
        "cc_code": str(user.cc_code) if user.cc_code else None,
        "custom_college_name": str(user.custom_college_name) if user.custom_college_name else None,
        "custom_cc_name": str(user.custom_cc_name) if user.custom_cc_name else None,
        "static_qr_code": str(user.static_qr_code) if user.static_qr_code else None,
        "has_totp": bool(user.has_totp),
        "is_active": bool(user.is_active),
        "session_expires_epoch": float(session_expires_epoch),
    }


def _deserialize_cached_session(
    data: dict[str, Any],
    session_id: str,
) -> Optional[tuple[AuthenticatedUser, float]]:
    cached_sid = data.get("session_id")
    if cached_sid is not None and str(cached_sid) != session_id:
        return None
    try:
        user = AuthenticatedUser(
            id=int(data["id"]),
            email=str(data["email"]),
            full_name=str(data["full_name"]),
            phone=str(data["phone"]) if data.get("phone") else None,
            role=str(data["role"]),
            college_id=int(data["college_id"]) if data.get("college_id") is not None else None,
            college_name=str(data["college_name"]) if data.get("college_name") else None,
            session_id=session_id,
            cc_code=str(data["cc_code"]) if data.get("cc_code") else None,
            custom_college_name=str(data["custom_college_name"]) if data.get("custom_college_name") else None,
            custom_cc_name=str(data["custom_cc_name"]) if data.get("custom_cc_name") else None,
            static_qr_code=str(data["static_qr_code"]) if data.get("static_qr_code") else None,
            qr_secret=None,
            totp_secret=None,
            is_active=bool(data.get("is_active", False)),
            _has_totp=bool(data.get("has_totp", False)) if "has_totp" in data else None,
        )
        session_expires_epoch = float(data["session_expires_epoch"])
    except Exception:
        return None
    if not user.is_active:
        return None
    return user, session_expires_epoch


def _build_authenticated_user(row: dict[str, Any], session_id: str) -> AuthenticatedUser:
    college_name = row.get("college_name") or row.get("custom_college_name")
    cc_code = row.get("college_cc_code") or row.get("custom_cc_name")
    return AuthenticatedUser(
        id=int(row["id"]),
        email=str(row["email"]),
        full_name=str(row["full_name"]),
        phone=str(row["phone"]) if row.get("phone") else None,
        role=str(row["role"]),
        college_id=int(row["college_id"]) if row.get("college_id") is not None else None,
        college_name=str(college_name) if college_name else None,
        session_id=session_id,
        cc_code=str(cc_code) if cc_code else None,
        custom_college_name=str(row["custom_college_name"]) if row.get("custom_college_name") else None,
        custom_cc_name=str(row["custom_cc_name"]) if row.get("custom_cc_name") else None,
        static_qr_code=str(row["static_qr_code"]) if row.get("static_qr_code") else None,
        qr_secret=str(row["qr_secret"]) if row.get("qr_secret") else None,
        totp_secret=str(row["totp_secret"]) if row.get("totp_secret") else None,
        is_active=bool(row["is_active"]),
    )


def create_session(
    db_or_conn: Union[Database, DBConnection],
    user_id: int,
    settings: Optional[Settings] = None,
    *,
    ip_address: str = "",
    user_agent: str = "",
    ttl_hours: Optional[int] = None,
) -> SessionCreated:
    """Create a revocable DB session with hashed refresh token."""
    cfg = settings or get_settings()
    hours = int(ttl_hours) if ttl_hours is not None else int(cfg.refresh_exp_hours)
    if hours < 1:
        raise ValueError("Session TTL hours must be >= 1")

    session_id = f"sess_{secrets.token_urlsafe(18)}"
    refresh_token = secrets.token_urlsafe(48)
    refresh_hash = hash_refresh_token(refresh_token)
    expires_at = (_utc_now() + timedelta(hours=hours)).isoformat()
    ip_hash = _hash_ip(ip_address)
    ua_clean = (user_agent or "")[:256]

    with _with_tx(db_or_conn) as conn:
        conn.execute(
            """
            INSERT INTO sessions (id, user_id, refresh_token_hash, ip_hash, user_agent, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, int(user_id), refresh_hash, ip_hash, ua_clean, expires_at),
        )

    return SessionCreated(
        session_id=session_id,
        user_id=int(user_id),
        refresh_token=refresh_token,
        expires_at=expires_at,
    )


def rotate_refresh_session(
    db_or_conn: Union[Database, DBConnection],
    refresh_token: str,
    settings: Optional[Settings] = None,
    *,
    ip_address: str = "",
    user_agent: str = "",
    request_id: str = "",
) -> SessionRotated:
    """Atomically rotate a refresh token, revoking the old session and issuing a new pair."""
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_REFRESH_TOKEN", "message": "Refresh token is required"},
        )

    cfg = settings or get_settings()
    token_hash = hash_refresh_token(refresh_token.strip())
    now = _utc_now()
    now_iso = now.isoformat()

    rejection_exc: Optional[HTTPException] = None
    rotated_result: Optional[SessionRotated] = None
    revoked_sid_to_invalidate = ""
    revoked_uid_to_invalidate: Optional[int] = None

    with _with_tx(db_or_conn) as conn:
        row = conn.fetchone_for_update(
            """
            SELECT
                s.id AS session_id,
                s.user_id AS session_user_id,
                s.expires_at AS session_expires_at,
                s.revoked_at AS session_revoked_at,
                s.rotated_to_session_id AS rotated_to_session_id,
                u.id, u.email, u.full_name, u.phone, u.role, u.college_id,
                u.custom_college_name, u.custom_cc_name, u.qr_secret,
                u.static_qr_code, u.totp_secret, u.is_active,
                c.name AS college_name, c.cc_code AS college_cc_code
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            LEFT JOIN colleges c ON c.id = u.college_id
            WHERE s.refresh_token_hash = ?
            """,
            (token_hash,),
            of="s",
        )

        if row is None:
            rejection_exc = HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INVALID_REFRESH_TOKEN", "message": "Invalid refresh token"},
            )
        else:
            old_sid = str(row["session_id"])
            uid = int(row["session_user_id"])

            if row["session_revoked_at"] is not None:
                grace_seconds = max(0, int(getattr(cfg, "refresh_reuse_grace_seconds", 10)))
                rotated_to_sid = str(row.get("rotated_to_session_id") or "").strip()
                elapsed_s = (now - _parse_utc_timestamp(row["session_revoked_at"])).total_seconds()
                tip_row: Optional[dict[str, Any]] = None

                if (
                    grace_seconds > 0
                    and rotated_to_sid
                    and 0.0 <= elapsed_s <= float(grace_seconds)
                    and bool(row["is_active"])
                    and _parse_utc_timestamp(row["session_expires_at"]) > now
                ):
                    visited: set[str] = {old_sid}
                    cur_sid = rotated_to_sid
                    max_hops = 3
                    for _ in range(max_hops):
                        if not cur_sid or cur_sid in visited:
                            break
                        visited.add(cur_sid)
                        candidate = conn.fetchone_for_update(
                            "SELECT id, expires_at, revoked_at, rotated_to_session_id FROM sessions WHERE id = ?",
                            (cur_sid,),
                        )
                        if candidate is None:
                            break
                        if candidate["revoked_at"] is None:
                            if _parse_utc_timestamp(candidate["expires_at"]) > now:
                                tip_row = candidate
                            break
                        next_sid = str(candidate.get("rotated_to_session_id") or "").strip()
                        hop_elapsed = (now - _parse_utc_timestamp(candidate["revoked_at"])).total_seconds()
                        if (
                            not next_sid
                            or next_sid in visited
                            or not (0.0 <= hop_elapsed <= float(grace_seconds))
                        ):
                            break
                        cur_sid = next_sid

                if tip_row is not None:
                    tip_sid = str(tip_row["id"])
                    auth_user = _build_authenticated_user(row, tip_sid)
                    access_token = create_access_token(
                        user_id=auth_user.id,
                        role=auth_user.role,
                        email=auth_user.email,
                        settings=cfg,
                        sid=tip_sid,
                    )
                    _log_security_event(
                        logging.INFO,
                        "refresh_token_grace_window_used",
                        request_id=request_id,
                        user_id=uid,
                        previous_session_id=old_sid,
                        session_id=tip_sid,
                    )
                    rotated_result = SessionRotated(
                        session_id=tip_sid,
                        previous_session_id=old_sid,
                        user=auth_user,
                        access_token=access_token,
                        refresh_token="",
                        expires_at=str(tip_row["expires_at"]),
                    )
                else:
                    # Refresh token replay/reuse detected: revoke all sessions for this user and commit
                    conn.execute(
                        "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                        (now_iso, uid),
                    )
                    revoked_sid_to_invalidate = old_sid
                    revoked_uid_to_invalidate = uid
                    _log_security_event(
                        logging.WARNING,
                        "refresh_token_reuse_detected",
                        request_id=request_id,
                        user_id=uid,
                        session_id=old_sid,
                    )
                    rejection_exc = HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={"code": "SESSION_REVOKED", "message": "Session has been revoked"},
                    )
            elif _parse_utc_timestamp(row["session_expires_at"]) <= now:
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                    (now_iso, old_sid),
                )
                revoked_sid_to_invalidate = old_sid
                rejection_exc = HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={"code": "SESSION_EXPIRED", "message": "Session has expired"},
                )
            elif not bool(row["is_active"]):
                conn.execute(
                    "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now_iso, uid),
                )
                revoked_sid_to_invalidate = old_sid
                revoked_uid_to_invalidate = uid
                rejection_exc = HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={"code": "USER_INACTIVE", "message": "User account is inactive"},
                )
            else:
                created = create_session(
                    conn,
                    uid,
                    cfg,
                    ip_address=ip_address,
                    user_agent=user_agent,
                )
                conn.execute(
                    "UPDATE sessions SET revoked_at = ?, rotated_to_session_id = ? WHERE id = ? AND revoked_at IS NULL",
                    (now_iso, created.session_id, old_sid),
                )
                revoked_sid_to_invalidate = old_sid
                auth_user = _build_authenticated_user(row, created.session_id)
                access_token = create_access_token(
                    user_id=auth_user.id,
                    role=auth_user.role,
                    email=auth_user.email,
                    settings=cfg,
                    sid=created.session_id,
                )
                rotated_result = SessionRotated(
                    session_id=created.session_id,
                    previous_session_id=old_sid,
                    user=auth_user,
                    access_token=access_token,
                    refresh_token=created.refresh_token,
                    expires_at=created.expires_at,
                )

    if revoked_sid_to_invalidate:
        invalidate_session_cache(revoked_sid_to_invalidate, mark_revoked=True)
    if revoked_uid_to_invalidate is not None:
        invalidate_user_auth_cache(revoked_uid_to_invalidate)
    if rejection_exc is not None:
        raise rejection_exc

    assert rotated_result is not None
    return rotated_result


def revoke_session(db_or_conn: Union[Database, DBConnection], session_id: str) -> bool:
    """Revoke a single session in DB and immediately invalidate bounded session caches."""
    if not session_id:
        return False
    now_iso = _utc_now().isoformat()
    with _with_tx(db_or_conn) as conn:
        cur = conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now_iso, session_id),
        )
        changed = int(getattr(cur, "rowcount", 0) or 0) > 0
    invalidate_session_cache(session_id, mark_revoked=True)
    return changed


def revoke_session_by_refresh_token(
    db_or_conn: Union[Database, DBConnection],
    refresh_token: str,
) -> bool:
    """Revoke a session using its raw refresh token (for cookie-only logout)."""
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        return False
    token_hash = hash_refresh_token(refresh_token.strip())
    now_iso = _utc_now().isoformat()
    with _with_tx(db_or_conn) as conn:
        row = conn.fetchone(
            "SELECT id, revoked_at FROM sessions WHERE refresh_token_hash = ?",
            (token_hash,),
        )
        if row is None:
            return False
        sid = str(row["id"])
        changed = False
        if row["revoked_at"] is None:
            cur = conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now_iso, sid),
            )
            changed = int(getattr(cur, "rowcount", 0) or 0) > 0
    invalidate_session_cache(sid, mark_revoked=True)
    return changed


def revoke_all_user_sessions(db_or_conn: Union[Database, DBConnection], user_id: int) -> int:
    """Revoke all active sessions for `user_id` and immediately invalidate caches."""
    uid = int(user_id)
    now_iso = _utc_now().isoformat()
    with _with_tx(db_or_conn) as conn:
        rows = conn.fetchall(
            "SELECT id FROM sessions WHERE user_id = ? AND revoked_at IS NULL",
            (uid,),
        )
        session_ids = [str(r["id"]) for r in rows]
        if session_ids:
            conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now_iso, uid),
            )
    for sid in session_ids:
        invalidate_session_cache(sid, mark_revoked=True)
    invalidate_user_auth_cache(uid)
    return len(session_ids)


# ---------------------------------------------------------------------------
# FastAPI Auth & RBAC Dependencies
# ---------------------------------------------------------------------------
def get_db(request: Request) -> Database:
    return request.app.state.db


def get_app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", get_settings())


def authenticate_bearer_token(
    token: str,
    db: Database,
    settings: Settings,
    *,
    request: Optional[Request] = None,
) -> AuthenticatedUser:
    """Validate HS256 JWT, active revocable session, and live `users.is_active` state."""
    try:
        payload = decode_access_token(token, settings)
        user_id = int(payload["sub"])
        role = str(payload["role"])
        sid = str(payload.get("sid") or "").strip()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Invalid or expired authentication token"},
        )

    if not sid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "SESSION_REQUIRED", "message": "Active session required"},
        )

    if _REVOKED_SESSION_CACHE.get(sid) is True:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "SESSION_REVOKED", "message": "Session has been revoked"},
        )

    now_epoch = time.time()
    distributed_active = SESSION_STORE.is_active
    lookup_user_epoch: Optional[int] = None
    if distributed_active:
        dist_cached = SESSION_STORE.get_cached_session(sid, user_id)
        if dist_cached == "REVOKED":
            _ACTIVE_SESSION_CACHE.delete(sid)
            _REVOKED_SESSION_CACHE.set(sid, True, ttl_seconds=_REVOKED_CACHE_TTL_SECONDS)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "SESSION_REVOKED", "message": "Session has been revoked"},
            )
        if isinstance(dist_cached, dict):
            rebuilt = _deserialize_cached_session(dist_cached, sid)
            if rebuilt is not None:
                dist_user, dist_expires_epoch = rebuilt
                if dist_expires_epoch > now_epoch and dist_user.id == user_id and dist_user.role == role:
                    if request is not None:
                        request.state.current_user = dist_user
                    return dist_user
        distributed_active = SESSION_STORE.is_active
        if distributed_active:
            lookup_user_epoch = SESSION_STORE.get_user_epoch(user_id)

    use_active_cache = (not distributed_active) and (not is_serverless_runtime(settings))
    lookup_gen = _next_cache_gen()
    if use_active_cache:
        cached: Optional[_CachedSessionEntry] = _ACTIVE_SESSION_CACHE.get(sid)
        invalidated_gen = _USER_INVALIDATED_AT_CACHE.get(str(user_id))
        if cached is not None:
            is_user_stale = invalidated_gen is not None and cached.cached_gen <= int(invalidated_gen)
            if not is_user_stale and cached.session_expires_epoch > now_epoch and cached.user.id == user_id and cached.user.role == role:
                if request is not None:
                    request.state.current_user = cached.user
                return cached.user
            _ACTIVE_SESSION_CACHE.delete(sid)

    with db.connection() as conn:
        row = conn.fetchone(
            """
            SELECT
                s.id AS session_id,
                s.user_id AS session_user_id,
                s.expires_at AS session_expires_at,
                s.revoked_at AS session_revoked_at,
                u.id, u.email, u.full_name, u.phone, u.role, u.college_id,
                u.custom_college_name, u.custom_cc_name, u.qr_secret,
                u.static_qr_code, u.totp_secret, u.is_active,
                c.name AS college_name, c.cc_code AS college_cc_code
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            LEFT JOIN colleges c ON c.id = u.college_id
            WHERE s.id = ?
            """,
            (sid,),
        )

    if row is None or int(row["session_user_id"]) != user_id:
        invalidate_session_cache(sid, mark_revoked=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "SESSION_NOT_FOUND", "message": "Session not found or expired"},
        )

    if row["session_revoked_at"] is not None:
        invalidate_session_cache(sid, mark_revoked=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "SESSION_REVOKED", "message": "Session has been revoked"},
        )

    expires_dt = _parse_utc_timestamp(row["session_expires_at"])
    if expires_dt <= _utc_now():
        invalidate_session_cache(sid, mark_revoked=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "SESSION_EXPIRED", "message": "Session has expired"},
        )

    if not bool(row["is_active"]):
        invalidate_session_cache(sid, mark_revoked=True)
        invalidate_user_auth_cache(user_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "USER_INACTIVE", "message": "User account not found or inactive"},
        )

    if str(row["role"]) != role:
        invalidate_session_cache(sid, mark_revoked=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ROLE_MISMATCH", "message": "Session role is no longer valid"},
        )

    auth_user = _build_authenticated_user(row, sid)
    remaining_s = max(0.0, expires_dt.timestamp() - now_epoch)
    if distributed_active and SESSION_STORE.is_active:
        dist_ttl_s = int(min(30.0, remaining_s))
        if dist_ttl_s > 0:
            SESSION_STORE.cache_session(
                sid,
                user_id,
                _serialize_cached_session(auth_user, expires_dt.timestamp()),
                ttl_seconds=dist_ttl_s,
                user_epoch=lookup_user_epoch,
            )
    elif use_active_cache:
        ttl_s = min(_SESSION_CACHE_TTL_SECONDS, remaining_s)
        if ttl_s > 0:
            _ACTIVE_SESSION_CACHE.set(
                sid,
                _CachedSessionEntry(
                    user=auth_user,
                    cached_gen=lookup_gen,
                    session_expires_epoch=expires_dt.timestamp(),
                ),
                ttl_seconds=ttl_s,
            )

    if request is not None:
        request.state.current_user = auth_user
    return auth_user


def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthenticatedUser:
    """FastAPI dependency returning the authenticated user with active session & live status."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Authentication required"},
        )
    return authenticate_bearer_token(credentials.credentials, db, settings, request=request)


def get_optional_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Optional[AuthenticatedUser]:
    """FastAPI dependency returning `AuthenticatedUser` if Bearer credentials are valid, else None."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    try:
        return authenticate_bearer_token(credentials.credentials, db, settings, request=request)
    except HTTPException:
        return None


def require_roles(*allowed_roles: str) -> Callable[[AuthenticatedUser], AuthenticatedUser]:
    """Build a FastAPI RBAC dependency enforcing `user.role in allowed_roles`."""

    def dependency(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "Insufficient permissions for this resource"},
            )
        return user

    return dependency


require_student = require_roles("student")
require_volunteer = require_roles("volunteer")
require_admin = require_roles("admin")


# ---------------------------------------------------------------------------
# Audit Mode Freeze Guard (`system_state.audit_mode.read_only_freeze`)
# ---------------------------------------------------------------------------
def get_audit_mode_state(db_or_conn: Union[Database, DBConnection]) -> dict[str, bool]:
    """Read `audit_mode` flags from `system_state`, defaulting to disabled."""
    use_store = not isinstance(db_or_conn, DBConnection) and SESSION_STORE.is_active
    if use_store:
        cached_state = SESSION_STORE.get_audit_mode()
        if cached_state is not None:
            return cached_state

    with _with_conn(db_or_conn) as conn:
        row = conn.fetchone(
            "SELECT value_json FROM system_state WHERE key = ?",
            ("audit_mode",),
        )
    if row is None:
        state = {"enabled": False, "read_only_freeze": False}
        if use_store:
            SESSION_STORE.set_audit_mode(None, state)
        return state

    raw = row.get("value_json")
    parsed: dict[str, Any]
    if isinstance(raw, dict):
        parsed = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            parsed = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            parsed = {}
    else:
        parsed = {}

    state = {
        "enabled": bool(parsed.get("enabled", False)),
        "read_only_freeze": bool(parsed.get("read_only_freeze", False)),
    }
    if use_store:
        SESSION_STORE.set_audit_mode(None, state)
    return state


def enforce_not_audit_frozen(
    db: Database,
    *,
    actor_id: Optional[int] = None,
    actor_role: str = "anonymous",
    request_id: str = "",
    ip_hash: str = "",
    endpoint: str = "",
    method: str = "",
) -> None:
    """Block non-admin mutations with 423 AUDIT_MODE_ACTIVE and write an immutable audit entry."""
    if actor_role == "admin":
        return

    state = get_audit_mode_state(db)
    if not state["read_only_freeze"]:
        return

    details = json.dumps(
        {"endpoint": endpoint, "method": method, "audit_mode": state},
        separators=(",", ":"),
        default=str,
    )
    with db.transaction() as conn:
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
                "AUDIT_MODE_BLOCKED",
                "system_state",
                "audit_mode",
                "blocked",
                "AUDIT_MODE_ACTIVE",
                ip_hash,
                details,
            ),
        )

    _log_security_event(
        logging.WARNING,
        "audit_mode_mutation_blocked",
        request_id=request_id,
        actor_id=actor_id,
        actor_role=actor_role,
        endpoint=endpoint,
        method=method,
    )
    raise HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail={
            "code": "AUDIT_MODE_ACTIVE",
            "message": "System is in Audit Mode (read-only freeze); non-admin mutations are disabled.",
        },
    )


def require_not_audit_frozen(
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> None:
    """FastAPI dependency blocking non-admin mutations when `read_only_freeze` is active."""
    actor: Optional[AuthenticatedUser] = getattr(request.state, "current_user", None)
    if actor is None:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            if token:
                try:
                    actor = authenticate_bearer_token(token, db, settings, request=request)
                except HTTPException:
                    actor = None

    client_host = get_client_ip(request, trusted_proxies=settings.trusted_proxies)
    enforce_not_audit_frozen(
        db,
        actor_id=actor.id if actor is not None else None,
        actor_role=actor.role if actor is not None else "anonymous",
        request_id=_resolve_request_id(request),
        ip_hash=_hash_ip(client_host),
        endpoint=request.url.path,
        method=request.method,
    )


# ---------------------------------------------------------------------------
# Pure-Stdlib RFC 6238 TOTP (Admin & Reset 2FA)
# ---------------------------------------------------------------------------
def _normalize_base32_secret(secret: str) -> bytes:
    clean = re.sub(r"[\s-]+", "", str(secret)).upper()
    if not clean:
        raise ValueError("Empty TOTP secret")
    padding = "=" * (-len(clean) % 8)
    return base64.b32decode(clean + padding, casefold=True)


def generate_totp_secret(length_bytes: int = 20) -> str:
    """Generate a 160-bit Base32 RFC 6238 TOTP secret (unpadded)."""
    if length_bytes < 10:
        raise ValueError("TOTP secret must be at least 10 bytes")
    return base64.b32encode(secrets.token_bytes(length_bytes)).decode("ascii").rstrip("=")


def totp_uri(
    secret: str,
    account_name: str,
    issuer: str = "EnvisionQR",
    *,
    period: int = 30,
    digits: int = 6,
    algorithm: str = "SHA1",
) -> str:
    """Build an `otpauth://totp/...` provisioning URI for authenticator apps."""
    clean_secret = re.sub(r"[\s-]+", "", str(secret)).upper()
    label = f"{quote(issuer)}:{quote(account_name)}"
    query = urlencode(
        {
            "secret": clean_secret,
            "issuer": issuer,
            "algorithm": algorithm.upper(),
            "digits": int(digits),
            "period": int(period),
        }
    )
    return f"otpauth://totp/{label}?{query}"


def _hotp(secret_bytes: bytes, counter: int, digits: int = 6) -> str:
    msg = struct.pack(">Q", int(counter))
    digest = hmac.new(secret_bytes, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    otp = binary % (10 ** int(digits))
    return f"{otp:0{int(digits)}d}"


def generate_totp_code(
    secret: str,
    *,
    for_time: Optional[int] = None,
    period: int = 30,
    digits: int = 6,
) -> str:
    """Compute the current RFC 6238 TOTP code for `secret`."""
    secret_bytes = _normalize_base32_secret(secret)
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // int(period)
    return _hotp(secret_bytes, counter, digits=digits)


def verify_totp(
    secret: str,
    code: str,
    *,
    window: int = 1,
    period: int = 30,
    digits: int = 6,
    for_time: Optional[int] = None,
) -> bool:
    """Verify RFC 6238 TOTP code across `±window` 30s steps using constant-time comparison."""
    if not isinstance(secret, str) or not isinstance(code, str):
        return False
    clean_code = code.strip().replace(" ", "")
    if len(clean_code) != int(digits) or not clean_code.isdigit():
        return False

    try:
        secret_bytes = _normalize_base32_secret(secret)
    except Exception:
        return False

    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // int(period)
    matched = False
    for offset in range(-abs(int(window)), abs(int(window)) + 1):
        step = counter + offset
        if step < 0:
            continue
        candidate = _hotp(secret_bytes, step, digits=digits)
        if hmac.compare_digest(clean_code, candidate):
            matched = True
    return matched


def verify_and_consume_totp(
    db_or_conn: Union[Database, DBConnection],
    user_id: int,
    secret: str,
    code: str,
    *,
    window: int = 1,
    period: int = 30,
    digits: int = 6,
    for_time: Optional[int] = None,
) -> bool:
    """Verify RFC 6238 TOTP and atomically consume the matching step to block replay."""
    if not isinstance(secret, str) or not isinstance(code, str):
        return False
    clean_code = code.strip().replace(" ", "")
    if len(clean_code) != int(digits) or not clean_code.isdigit():
        return False

    try:
        secret_bytes = _normalize_base32_secret(secret)
    except Exception:
        return False

    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // int(period)
    matched_step: Optional[int] = None
    for offset in range(-abs(int(window)), abs(int(window)) + 1):
        step = counter + offset
        if step < 0:
            continue
        candidate = _hotp(secret_bytes, step, digits=digits)
        if hmac.compare_digest(clean_code, candidate):
            matched_step = step

    if matched_step is None:
        return False

    with _with_tx(db_or_conn) as conn:
        row = conn.fetchone(
            "SELECT totp_last_used_step FROM users WHERE id = ?",
            (int(user_id),),
        )
        if row is not None and row.get("totp_last_used_step") is not None:
            if matched_step <= int(row["totp_last_used_step"]):
                return False
        cur = conn.execute(
            """
            UPDATE users
            SET totp_last_used_step = ?
            WHERE id = ? AND (totp_last_used_step IS NULL OR totp_last_used_step < ?)
            """,
            (matched_step, int(user_id), matched_step),
        )
        return int(getattr(cur, "rowcount", 0) or 0) == 1


# ---------------------------------------------------------------------------
# HMAC-SHA256 Rotating QR Tokens (`env2.<id>.<bucket>.<nonce>.<sig>`)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ParsedQRToken:
    """Parsed structural fields of a rotating `env2` QR token."""

    student_id: int
    bucket: int
    nonce: str
    signature_b64: str


@dataclass(frozen=True)
class QRVerifyTokenResult:
    """Outcome of verifying a rotating or static QR token (truthy iff `valid`)."""

    valid: bool
    student_id: Optional[int]
    token_kind: Literal["rotating", "static", "invalid"]
    reason: str
    bucket: Optional[int] = None

    def __bool__(self) -> bool:
        return self.valid


def get_qr_bucket(for_time: Optional[int] = None, rotation_seconds: int = 30) -> int:
    """Return integer time bucket for rotating QR tokens."""
    ts = int(time.time()) if for_time is None else int(for_time)
    return ts // max(5, int(rotation_seconds))


def _derive_qr_hmac_key(qr_secret: str, server_secret: str = "") -> bytes:
    if server_secret:
        return hashlib.sha256(f"{server_secret}:{qr_secret}".encode("utf-8")).digest()
    return qr_secret.encode("utf-8")


def _is_static_qr_allowed(settings: Optional[Settings] = None) -> bool:
    raw = os.getenv("ALLOW_STATIC_QR_FALLBACK", "").strip().lower()
    if raw:
        return raw in {"1", "true", "yes", "on"}
    if settings is not None and hasattr(settings, "allow_static_qr_fallback"):
        return bool(getattr(settings, "allow_static_qr_fallback"))
    return False


def parse_qr_token(token: str) -> Optional[ParsedQRToken]:
    """Parse an `env2.<student_id>.<bucket>.<nonce>.<sig>` token without verifying signature."""
    if not isinstance(token, str):
        return None
    clean = token.strip()
    if not clean.startswith("env2."):
        return None
    parts = clean.split(".")
    if len(parts) != 5:
        return None
    prefix, sid_str, bucket_str, nonce, sig_b64 = parts
    if prefix != "env2" or not sid_str.isdigit() or not bucket_str.isdigit():
        return None
    student_id = int(sid_str)
    bucket = int(bucket_str)
    if student_id <= 0 or bucket < 0 or not _QR_NONCE_RE.match(nonce) or not sig_b64:
        return None
    return ParsedQRToken(
        student_id=student_id,
        bucket=bucket,
        nonce=nonce,
        signature_b64=sig_b64,
    )


def sign_qr_token(
    student_id: int,
    qr_secret: str,
    bucket: Optional[int] = None,
    *,
    nonce: Optional[str] = None,
    settings: Optional[Settings] = None,
    server_secret: str = "",
    rotation_seconds: Optional[int] = None,
) -> str:
    """Sign a rotating HMAC-SHA256 QR token: `env2.<id>.<bucket>.<nonce>.<sig>`."""
    if int(student_id) <= 0:
        raise ValueError("student_id must be positive")
    if not isinstance(qr_secret, str) or not qr_secret:
        raise ValueError("qr_secret must be non-empty")

    rot = int(rotation_seconds) if rotation_seconds is not None else (
        int(settings.qr_rotation_seconds) if settings is not None else 30
    )
    ts_bucket = get_qr_bucket(rotation_seconds=rot) if bucket is None else int(bucket)
    if ts_bucket < 0:
        raise ValueError("bucket must be non-negative")

    token_nonce = nonce if nonce is not None else secrets.token_urlsafe(6)
    if not _QR_NONCE_RE.match(token_nonce):
        raise ValueError("Invalid QR nonce format")

    effective_server_secret = server_secret or (settings.qr_hmac_secret if settings is not None else "")
    key_bytes = _derive_qr_hmac_key(qr_secret, effective_server_secret)
    msg = f"env2.{int(student_id)}.{ts_bucket}.{token_nonce}".encode("utf-8")
    sig = _b64url_encode(hmac.new(key_bytes, msg, hashlib.sha256).digest())
    return f"env2.{int(student_id)}.{ts_bucket}.{token_nonce}.{sig}"


def verify_qr_token(
    token: str,
    qr_secret: Optional[str] = None,
    *,
    expected_student_id: Optional[int] = None,
    expected_static_code: Optional[str] = None,
    allow_static: Optional[bool] = None,
    settings: Optional[Settings] = None,
    server_secret: Optional[str] = None,
    current_bucket: Optional[int] = None,
    rotation_seconds: Optional[int] = None,
    window_buckets: Optional[int] = None,
) -> QRVerifyTokenResult:
    """Verify a rotating `env2` HMAC-SHA256 QR token or config-gated static fallback code."""
    if not isinstance(token, str) or not token.strip():
        return QRVerifyTokenResult(
            valid=False,
            student_id=None,
            token_kind="invalid",
            reason="malformed",
        )

    clean = token.strip()
    if clean.startswith("env2."):
        parsed = parse_qr_token(clean)
        if parsed is None:
            return QRVerifyTokenResult(
                valid=False,
                student_id=None,
                token_kind="invalid",
                reason="malformed",
            )
        if expected_student_id is not None and parsed.student_id != int(expected_student_id):
            return QRVerifyTokenResult(
                valid=False,
                student_id=parsed.student_id,
                token_kind="rotating",
                reason="student_mismatch",
                bucket=parsed.bucket,
            )
        if not qr_secret:
            return QRVerifyTokenResult(
                valid=False,
                student_id=parsed.student_id,
                token_kind="rotating",
                reason="missing_secret",
                bucket=parsed.bucket,
            )

        effective_server_secret = (
            server_secret
            if server_secret is not None
            else (settings.qr_hmac_secret if settings is not None else "")
        )
        key_bytes = _derive_qr_hmac_key(qr_secret, effective_server_secret)
        msg = f"env2.{parsed.student_id}.{parsed.bucket}.{parsed.nonce}".encode("utf-8")
        expected_sig = hmac.new(key_bytes, msg, hashlib.sha256).digest()
        try:
            actual_sig = _b64url_decode(parsed.signature_b64)
        except Exception:
            return QRVerifyTokenResult(
                valid=False,
                student_id=parsed.student_id,
                token_kind="rotating",
                reason="malformed_signature",
                bucket=parsed.bucket,
            )

        if not hmac.compare_digest(expected_sig, actual_sig):
            return QRVerifyTokenResult(
                valid=False,
                student_id=parsed.student_id,
                token_kind="rotating",
                reason="invalid_signature",
                bucket=parsed.bucket,
            )

        rot = int(rotation_seconds) if rotation_seconds is not None else (
            int(settings.qr_rotation_seconds) if settings is not None else 30
        )
        wb = int(window_buckets) if window_buckets is not None else (
            int(settings.qr_window_buckets) if settings is not None else 3
        )
        max_skew = max(0, (wb - 1) // 2)
        now_bucket = get_qr_bucket(rotation_seconds=rot) if current_bucket is None else int(current_bucket)
        if abs(now_bucket - parsed.bucket) > max_skew:
            return QRVerifyTokenResult(
                valid=False,
                student_id=parsed.student_id,
                token_kind="rotating",
                reason="expired",
                bucket=parsed.bucket,
            )

        return QRVerifyTokenResult(
            valid=True,
            student_id=parsed.student_id,
            token_kind="rotating",
            reason="ok",
            bucket=parsed.bucket,
        )

    # Static QR fallback (`ENV-XXX-YYYY`), strictly gated by config
    static_allowed = allow_static if allow_static is not None else _is_static_qr_allowed(settings)
    if not static_allowed:
        return QRVerifyTokenResult(
            valid=False,
            student_id=None,
            token_kind="static",
            reason="static_qr_disabled",
        )
    if not expected_static_code:
        return QRVerifyTokenResult(
            valid=False,
            student_id=None,
            token_kind="static",
            reason="missing_static_code",
        )
    if hmac.compare_digest(clean, expected_static_code.strip()):
        return QRVerifyTokenResult(
            valid=True,
            student_id=expected_student_id,
            token_kind="static",
            reason="ok",
        )
    return QRVerifyTokenResult(
        valid=False,
        student_id=None,
        token_kind="static",
        reason="invalid_static_code",
    )
