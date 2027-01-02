"""Pure-ASGI Edge Shield, PoW/Turnstile challenge, JSON error handlers, and DB idempotency."""

from __future__ import annotations

import anyio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request

try:
    import httpx  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional fallback when httpx missing
    httpx = None  # type: ignore[assignment]

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .cache import BoundedTTLCache
from .config import Settings, get_settings
from .db import DBConnection, Database, DuplicateRecordError
from .engine.fast_json import dumps_bytes as _fast_dumps_bytes, loads as _fast_loads
from .engine.timing import time_phase
from .rate_limit import BoundedTokenBucketShield, get_client_ip, is_trusted_proxy_request
from .security import decode_access_token

logger = logging.getLogger("envision.edge")

CSV_IMPORT_MAX_BODY_BYTES = 1_048_576  # 1 MB max for admin bulk CSV import
_CSV_IMPORT_PATHS = frozenset({"/api/admin/users/import-csv", "/api/v1/admin/users/import-csv"})
_EMAIL_KEYED_AUTH_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/v1/auth/login",
    }
)
_CSRF_COOKIE_AUTH_PATHS = frozenset(
    {
        "/api/auth/refresh",
        "/api/v1/auth/refresh",
        "/api/auth/logout",
        "/api/v1/auth/logout",
    }
)
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://challenges.cloudflare.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob:; "
    "connect-src 'self' https://challenges.cloudflare.com; "
    "frame-src https://challenges.cloudflare.com; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

_HTTP_ERROR_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    408: "REQUEST_TIMEOUT",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    423: "AUDIT_MODE_ACTIVE",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


def _hash_ip(ip: str) -> str:
    return hashlib.sha256(ip.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _normalize_path(path: str) -> str:
    if len(path) > 1 and path.endswith("/"):
        return path.rstrip("/")
    return path


def _sanitize_request_id(raw: Optional[str]) -> str:
    if raw:
        candidate = raw.strip()
        if _REQUEST_ID_RE.match(candidate):
            return candidate
    return f"req_{secrets.token_hex(8)}"


def _extract_scope_header(scope: Scope, name: bytes) -> Optional[str]:
    target = name.lower()
    for k, v in scope.get("headers") or ():
        if bytes(k).lower() == target:
            return bytes(v).decode("latin-1")
    return None


def _normalize_origin_tuple(scheme: str, netloc: str) -> tuple[str, str]:
    s = scheme.strip().lower()
    h = netloc.strip().lower()
    if s == "http" and h.endswith(":80"):
        h = h[:-3]
    elif s == "https" and h.endswith(":443"):
        h = h[:-4]
    return s, h


def _is_csrf_allowed(
    scope: Scope,
    settings: Settings,
    *,
    is_https: bool,
    trusted_proxy: bool,
) -> bool:
    """Validate Origin / Sec-Fetch-Site on cookie-authenticated state-changing auth routes."""
    sec_fetch_site = (_extract_scope_header(scope, b"sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False

    origin_raw = _extract_scope_header(scope, b"origin")
    if not origin_raw or not origin_raw.strip():
        return True

    try:
        parsed_origin = urllib.parse.urlparse(origin_raw.strip())
    except ValueError:
        return False

    origin_scheme, origin_netloc = _normalize_origin_tuple(
        parsed_origin.scheme, parsed_origin.netloc
    )
    if origin_scheme not in {"http", "https"} or not origin_netloc:
        return False

    for allowed in settings.cors_origins:
        clean_allowed = str(allowed).strip()
        if not clean_allowed or clean_allowed == "*":
            continue
        try:
            parsed_allowed = urllib.parse.urlparse(clean_allowed)
        except ValueError:
            continue
        if _normalize_origin_tuple(parsed_allowed.scheme, parsed_allowed.netloc) == (
            origin_scheme,
            origin_netloc,
        ):
            return True

    raw_host = ""
    if trusted_proxy:
        xfh = _extract_scope_header(scope, b"x-forwarded-host") or ""
        if xfh:
            raw_host = xfh.split(",", 1)[0].strip()
    if not raw_host:
        raw_host = (_extract_scope_header(scope, b"host") or "").strip()
    if not raw_host:
        server = scope.get("server")
        if server and len(server) >= 2 and server[0]:
            port = int(server[1])
            default_port = 443 if is_https else 80
            raw_host = str(server[0]) if port == default_port else f"{server[0]}:{port}"

    if not raw_host:
        return False

    expected_scheme = "https" if is_https else str(scope.get("scheme") or "http").lower()
    return _normalize_origin_tuple(expected_scheme, raw_host) == (origin_scheme, origin_netloc)


def _extract_email_hash_from_body(body_bytes: bytes) -> Optional[str]:
    """Safely extract and hash `email` or `target` from a bounded JSON payload."""
    if not body_bytes:
        return None
    try:
        parsed = _fast_loads(body_bytes)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    raw_val = parsed.get("email") or parsed.get("target")
    if not isinstance(raw_val, str):
        return None
    clean = raw_val.strip().lower()
    if not clean:
        return None
    return hashlib.sha256(clean.encode("utf-8", errors="ignore")).hexdigest()[:16]


async def _read_bounded_body(receive: Receive, max_bytes: int) -> tuple[bytes, bool, bool, int]:
    """Read request body chunks up to `max_bytes`; returns `(body, disconnected, too_large, size)`."""
    buffered = bytearray()
    more_body = True
    disconnected = False
    while more_body:
        message = await receive()
        msg_type = message.get("type")
        if msg_type == "http.disconnect":
            disconnected = True
            break
        if msg_type == "http.request":
            chunk = message.get("body", b"")
            if chunk:
                buffered.extend(chunk)
                if len(buffered) > max_bytes:
                    return b"", disconnected, True, len(buffered)
            more_body = bool(message.get("more_body", False))
        else:
            more_body = False
    return bytes(buffered), disconnected, False, len(buffered)


def _make_replay_receive(receive: Receive, body_bytes: bytes, disconnected: bool) -> Receive:
    sent_to_app = False

    async def _replay_receive() -> Message:
        nonlocal sent_to_app
        if not sent_to_app:
            sent_to_app = True
            if disconnected and not body_bytes:
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return await receive()

    return _replay_receive


def error_envelope(code: str, message: str, request_id: str) -> dict[str, Any]:
    """Build standard API error envelope: {error: {code, message, requestId}}."""
    return {
        "error": {
            "code": code,
            "message": message,
            "requestId": request_id,
        }
    }


def _security_headers(
    *,
    path: str,
    is_https: bool,
    request_id: str,
    existing_headers: Sequence[tuple[bytes, bytes]] = (),
) -> list[tuple[bytes, bytes]]:
    headers = [(bytes(k), bytes(v)) for k, v in existing_headers]
    existing_keys = {k.lower() for k, _ in headers}

    def _set_default(key: bytes, value: bytes) -> None:
        if key.lower() not in existing_keys:
            headers.append((key, value))
            existing_keys.add(key.lower())

    def _set_override(key: bytes, value: bytes) -> None:
        low = key.lower()
        nonlocal headers
        headers = [(k, v) for k, v in headers if k.lower() != low]
        headers.append((key, value))
        existing_keys.add(low)

    _set_override(b"x-request-id", request_id.encode("latin-1"))
    _set_default(b"x-content-type-options", b"nosniff")
    _set_default(b"x-frame-options", b"DENY")
    _set_default(b"referrer-policy", b"no-referrer")
    _set_default(b"content-security-policy", _DEFAULT_CSP.encode("latin-1"))
    _set_default(b"permissions-policy", b"camera=(self), microphone=(), geolocation=()")
    if path.startswith("/api/"):
        _set_default(b"cache-control", b"no-store")
    if is_https:
        _set_default(b"strict-transport-security", b"max-age=31536000; includeSubDomains")
    return headers


class EdgeShieldMiddleware:
    """Pure-ASGI outer shield: request IDs, pre-parse body limits, anti-flood, and security headers."""

    def __init__(
        self,
        app: ASGIApp,
        settings: Optional[Settings] = None,
        shield: Optional[BoundedTokenBucketShield] = None,
    ) -> None:
        self.app = app
        self._explicit_settings = settings
        self._explicit_shield = shield

    def _resolve_settings(self, scope: Scope) -> Settings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        app_obj = scope.get("app")
        state = getattr(app_obj, "state", None) if app_obj is not None else None
        cfg = getattr(state, "settings", None) if state is not None else None
        return cfg if cfg is not None else get_settings()

    def _resolve_shield(self, scope: Scope, settings: Settings) -> Optional[BoundedTokenBucketShield]:
        if self._explicit_shield is not None:
            return self._explicit_shield
        app_obj = scope.get("app")
        state = getattr(app_obj, "state", None) if app_obj is not None else None
        shield = getattr(state, "shield", None) if state is not None else None
        if isinstance(shield, BoundedTokenBucketShield):
            return shield
        if state is not None:
            created = BoundedTokenBucketShield.from_settings(settings)
            state.shield = created
            return created
        return None

    def _max_body_bytes_for_path(self, path: str, settings: Settings) -> int:
        if _normalize_path(path) in _CSV_IMPORT_PATHS:
            return CSV_IMPORT_MAX_BODY_BYTES
        return int(settings.max_json_body_bytes)

    async def _send_json_error(
        self,
        send: Send,
        *,
        status_code: int,
        code: str,
        message: str,
        request_id: str,
        path: str,
        is_https: bool,
        extra_headers: Sequence[tuple[bytes, bytes]] = (),
    ) -> None:
        body = json.dumps(error_envelope(code, message, request_id)).encode("utf-8")
        base_headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            *extra_headers,
        ]
        headers = _security_headers(
            path=path,
            is_https=is_https,
            request_id=request_id,
            existing_headers=base_headers,
        )
        await send({"type": "http.response.start", "status": status_code, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        path = str(scope.get("path") or "/")
        method = str(scope.get("method") or "GET").upper()
        settings = self._resolve_settings(scope)
        shield = self._resolve_shield(scope, settings)

        request_id = _sanitize_request_id(_extract_scope_header(scope, b"x-request-id"))
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["edge_shield_active"] = bool(shield is not None and shield.enabled)

        raw_proto = _extract_scope_header(scope, b"x-forwarded-proto")
        trusted_proxy: Optional[bool] = None
        if raw_proto:
            trusted_proxy = is_trusted_proxy_request(
                scope,
                trusted_proxies=settings.trusted_proxies,
                allow_testclient=not settings.is_prod,
            )
            first_proto = raw_proto.split(",", 1)[0].strip().lower() if trusted_proxy else ""
        else:
            first_proto = ""
        is_https = scope.get("scheme") == "https" or first_proto == "https"
        client_ip = get_client_ip(scope, trusted_proxies=settings.trusted_proxies)
        norm_path = _normalize_path(path)

        # Fast-path: drop already-banned flood IPs in O(1) before header/body parsing
        if shield is not None and shield.enabled and shield.enable_ip_ban and norm_path not in shield.health_paths:
            banned, ban_retry = shield.is_ip_banned(client_ip)
            if banned:
                await self._send_json_error(
                    send,
                    status_code=429,
                    code="RATE_LIMITED",
                    message="IP temporarily banned after repeated rate-limit violations",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                    extra_headers=[(b"retry-after", str(ban_retry).encode("ascii"))],
                )
                return

        # 0. Origin / Sec-Fetch-Site CSRF guard on cookie-authenticated auth routes
        if method == "POST" and norm_path in _CSRF_COOKIE_AUTH_PATHS:
            if trusted_proxy is None:
                trusted_proxy = is_trusted_proxy_request(
                    scope,
                    trusted_proxies=settings.trusted_proxies,
                    allow_testclient=not settings.is_prod,
                )
            if not _is_csrf_allowed(
                scope,
                settings,
                is_https=is_https,
                trusted_proxy=trusted_proxy,
            ):
                logger.warning(
                    json.dumps(
                        {
                            "event": "edge_shield_csrf_rejected",
                            "request_id": request_id,
                            "path": path,
                            "method": method,
                            "ip_hash": _hash_ip(client_ip),
                        }
                    )
                )
                await self._send_json_error(
                    send,
                    status_code=403,
                    code="CSRF_REJECTED",
                    message="Cross-site request rejected",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                )
                return

        # 1. Pre-parse Content-Length check (drops oversized payloads before touching FastAPI/DB)
        max_bytes = self._max_body_bytes_for_path(path, settings)
        content_length_raw = _extract_scope_header(scope, b"content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw.strip())
                if content_length < 0:
                    raise ValueError("negative content-length")
            except ValueError:
                await self._send_json_error(
                    send,
                    status_code=400,
                    code="BAD_REQUEST",
                    message="Invalid Content-Length header",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                )
                return
            if content_length > max_bytes:
                logger.warning(
                    json.dumps(
                        {
                            "event": "edge_shield_payload_too_large",
                            "request_id": request_id,
                            "path": path,
                            "method": method,
                            "content_length": content_length,
                            "max_bytes": max_bytes,
                            "ip_hash": _hash_ip(client_ip),
                        }
                    )
                )
                await self._send_json_error(
                    send,
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                    message=f"Request body exceeds maximum allowed size ({max_bytes} bytes)",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                )
                return

        # Extract verified Bearer JWT subject so CGNAT users get isolated per-user buckets
        subject_key: Optional[str] = None
        auth_header = _extract_scope_header(scope, b"authorization")
        if auth_header and auth_header[:7].lower() == "bearer ":
            bearer_token = auth_header[7:].strip()
            if bearer_token:
                try:
                    jwt_payload = decode_access_token(bearer_token, settings)
                    sub_id = str(jwt_payload.get("sub") or "").strip()
                    if sub_id:
                        subject_key = f"user:{sub_id}"
                        state["rate_limit_subject"] = subject_key
                except Exception:
                    subject_key = None

        # Pre-read bounded body on email-keyed auth routes to derive `ip:<ip>:email_hash`
        # Fast-path: skip body read/JSON parse when global burst shield is already saturated.
        downstream_receive = receive
        body_buffered = False
        if (
            shield is not None
            and shield.enabled
            and method == "POST"
            and norm_path in _EMAIL_KEYED_AUTH_PATHS
        ):
            global_entry = shield._buckets.get("global:__all__")
            global_saturated = (
                global_entry is not None
                and global_entry.tokens < 1.0
                and (time.monotonic() - global_entry.last_refill) * shield.global_rule.refill_rate_per_sec < 1.0
            )
            if not global_saturated:
                body_bytes, disconnected, too_large, received_bytes = await _read_bounded_body(
                    receive, max_bytes
                )
                if too_large:
                    logger.warning(
                        json.dumps(
                            {
                                "event": "edge_shield_stream_payload_too_large",
                                "request_id": request_id,
                                "path": path,
                                "method": method,
                                "received_bytes": received_bytes,
                                "max_bytes": max_bytes,
                                "ip_hash": _hash_ip(client_ip),
                            }
                        )
                    )
                    await self._send_json_error(
                        send,
                        status_code=413,
                        code="PAYLOAD_TOO_LARGE",
                        message=f"Request body exceeds maximum allowed size ({max_bytes} bytes)",
                        request_id=request_id,
                        path=path,
                        is_https=is_https,
                    )
                    return
                body_buffered = True
                downstream_receive = _make_replay_receive(receive, body_bytes, disconnected)
                email_hash = _extract_email_hash_from_body(body_bytes)
                if email_hash:
                    subject_key = email_hash
                    state["rate_limit_subject"] = f"ip:{client_ip}:{email_hash}"

        # 2. In-memory anti-flood token bucket + sliding window + offloaded Redis auth sync
        if shield is not None:
            decision, auth_key = shield.check_request_local(
                ip=client_ip,
                path=path,
                method=method,
                subject_key=subject_key,
            )
            if decision.allowed and auth_key is not None and shield.has_shared_auth_cache():
                shared = await anyio.to_thread.run_sync(shield._check_shared_auth_limit, auth_key)
                if shared is not None and not shared[0]:
                    decision = shield.record_shared_auth_rejection(client_ip, shared[1])
            if not decision.allowed:
                logger.warning(
                    json.dumps(
                        {
                            "event": "edge_shield_rate_limited",
                            "request_id": request_id,
                            "path": path,
                            "method": method,
                            "rule": decision.rule,
                            "banned": decision.banned,
                            "retry_after": decision.retry_after,
                            "ip_hash": _hash_ip(client_ip),
                        }
                    )
                )
                await self._send_json_error(
                    send,
                    status_code=429,
                    code="RATE_LIMITED",
                    message=decision.reason or "Too many requests. Please retry shortly.",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                    extra_headers=[(b"retry-after", str(decision.retry_after).encode("ascii"))],
                )
                return

        # 3. Streamed/chunked body cap enforcement BEFORE FastAPI parses JSON
        if not body_buffered and method in {"POST", "PUT", "PATCH", "DELETE"}:
            body_bytes, disconnected, too_large, received_bytes = await _read_bounded_body(
                receive, max_bytes
            )
            if too_large:
                logger.warning(
                    json.dumps(
                        {
                            "event": "edge_shield_stream_payload_too_large",
                            "request_id": request_id,
                            "path": path,
                            "method": method,
                            "received_bytes": received_bytes,
                            "max_bytes": max_bytes,
                            "ip_hash": _hash_ip(client_ip),
                        }
                    )
                )
                await self._send_json_error(
                    send,
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                    message=f"Request body exceeds maximum allowed size ({max_bytes} bytes)",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                )
                return
            downstream_receive = _make_replay_receive(receive, body_bytes, disconnected)

        # 4. Forward to FastAPI while injecting security headers & correlation ID
        status_code_seen = 500
        response_started = False

        async def _wrapped_send(message: Message) -> None:
            nonlocal status_code_seen, response_started
            if message.get("type") == "http.response.start":
                response_started = True
                status_code_seen = int(message.get("status", 200))
                message = {
                    **message,
                    "headers": _security_headers(
                        path=path,
                        is_https=is_https,
                        request_id=request_id,
                        existing_headers=message.get("headers") or (),
                    ),
                }
            await send(message)

        try:
            await self.app(scope, downstream_receive, _wrapped_send)
        except Exception:
            logger.error(
                json.dumps(
                    {
                        "event": "edge_shield_unhandled_exception",
                        "request_id": request_id,
                        "method": method,
                        "path": path,
                        "ip_hash": _hash_ip(client_ip),
                    }
                ),
                exc_info=True,
            )
            if not response_started:
                await self._send_json_error(
                    send,
                    status_code=500,
                    code="INTERNAL_ERROR",
                    message="An unexpected internal error occurred.",
                    request_id=request_id,
                    path=path,
                    is_https=is_https,
                )
                status_code_seen = 500
        finally:
            duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            log_level = logging.WARNING if status_code_seen >= 400 else logging.INFO
            logger.log(
                log_level,
                json.dumps(
                    {
                        "event": "http_request",
                        "request_id": request_id,
                        "method": method,
                        "path": path,
                        "status_code": status_code_seen,
                        "duration_ms": duration_ms,
                        "ip_hash": _hash_ip(client_ip),
                    }
                ),
            )


def _has_leading_zero_bits(digest: bytes, difficulty: int) -> bool:
    if difficulty <= 0:
        return True
    full_bytes, rem_bits = divmod(difficulty, 8)
    if full_bytes > len(digest):
        return False
    for idx in range(full_bytes):
        if digest[idx] != 0:
            return False
    if rem_bits:
        mask = (0xFF << (8 - rem_bits)) & 0xFF
        if digest[full_bytes] & mask != 0:
            return False
    return True


class ChallengeService:
    """Cloudflare Turnstile + stateless SHA-256 Proof-of-Work challenge verifier."""

    _CHALLENGE_ERROR_MESSAGES = {
        "POW_MISSING": "Security challenge or Proof-of-Work solution is missing",
        "POW_EXPIRED": "Proof-of-Work challenge has expired; please request a new challenge",
        "POW_BAD_SIGNATURE": "Proof-of-Work challenge signature is invalid",
        "POW_INVALID_NONCE": "Proof-of-Work solution nonce is invalid",
        "POW_REPLAYED": "Proof-of-Work challenge has already been used",
        "POW_UNAVAILABLE": "Security challenge verification is temporarily unavailable; please retry",
        "TURNSTILE_FAILED": "Human verification failed; please complete the security check again",
    }

    def __init__(
        self,
        settings: Optional[Settings] = None,
        replay_cache: Optional[BoundedTTLCache] = None,
        db: Optional[Database] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._used_challenges = replay_cache or BoundedTTLCache(max_entries=10000, default_ttl=300.0)
        self._hmac_key = hashlib.sha256(f"pow:{self.settings.jwt_secret}".encode("utf-8")).digest()
        self.db = db
        self._last_pow_cleanup = 0.0
        self._ts_lock = threading.Lock()
        self._ts_client: Any = None
        self._ts_failures = 0
        self._ts_open_until = 0.0

    def _get_turnstile_client(self) -> Any:
        if httpx is None:
            return None
        with self._ts_lock:
            if self._ts_client is None:
                self._ts_client = httpx.Client(
                    timeout=httpx.Timeout(2.5, connect=1.5),
                    limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=45.0),
                    headers={"User-Agent": "Envision-Auth/1.0"},
                )
            return self._ts_client

    def close(self) -> None:
        """Close the shared Turnstile keep-alive HTTP client if initialized."""
        with self._ts_lock:
            client = self._ts_client
            self._ts_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _sign_challenge(self, challenge_id: str, prefix: str, difficulty: int, expires_at: int) -> str:
        msg = f"{challenge_id}:{prefix}:{difficulty}:{expires_at}".encode("utf-8")
        digest = hmac.new(self._hmac_key, msg, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    @staticmethod
    def pack_challenge_token(challenge: dict[str, Any]) -> str:
        """Encode a challenge payload into a compact opaque string token."""
        raw = _fast_dumps_bytes(
            {
                "id": challenge["challenge_id"],
                "p": challenge["prefix"],
                "d": int(challenge["difficulty"]),
                "e": int(challenge["expires_at"]),
                "s": challenge["signature"],
            }
        )
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    @staticmethod
    def unpack_challenge_token(token: str) -> Optional[dict[str, Any]]:
        clean = (token or "").strip()
        if not clean:
            return None
        try:
            padded = clean + ("=" * (-len(clean) % 4))
            data = _fast_loads(base64.urlsafe_b64decode(padded))
            if not isinstance(data, dict):
                return None
            if {"challenge_id", "prefix", "difficulty", "expires_at", "signature"} <= data.keys():
                return data
            if {"id", "p", "d", "e", "s"} <= data.keys():
                return {
                    "challenge_id": data["id"],
                    "prefix": data["p"],
                    "difficulty": data["d"],
                    "expires_at": data["e"],
                    "signature": data["s"],
                }
        except Exception:
            return None
        return None

    def issue_pow_challenge(self, ttl_seconds: int = 180) -> dict[str, Any]:
        """Issue a signed stateless SHA-256 Proof-of-Work challenge."""
        challenge_id = secrets.token_hex(12)
        prefix = secrets.token_urlsafe(16)
        difficulty = int(self.settings.pow_difficulty)
        expires_at = int(time.time()) + max(15, int(ttl_seconds))
        signature = self._sign_challenge(challenge_id, prefix, difficulty, expires_at)
        payload = {
            "challenge_id": challenge_id,
            "prefix": prefix,
            "difficulty": difficulty,
            "expires_at": expires_at,
            "signature": signature,
            "turnstile_enabled": bool(self.settings.turnstile_secret_key),
            "turnstile_site_key": self.settings.turnstile_site_key,
        }
        payload["challenge_token"] = self.pack_challenge_token(payload)
        return payload

    @staticmethod
    def solve_pow_challenge(prefix: str, difficulty: int, max_attempts: int = 5_000_000) -> str:
        """Compute a valid PoW nonce for tests or trusted local clients."""
        for nonce in range(max_attempts):
            nonce_str = str(nonce)
            digest = hashlib.sha256(f"{prefix}:{nonce_str}".encode("utf-8")).digest()
            if _has_leading_zero_bits(digest, difficulty):
                return nonce_str
        raise RuntimeError("Exceeded max_attempts solving PoW challenge")

    def verify_pow_detailed(
        self,
        *,
        challenge_id: str,
        prefix: str,
        difficulty: int,
        expires_at: int,
        signature: str,
        pow_nonce: str,
    ) -> tuple[bool, str]:
        """Verify HMAC signature, expiration, SHA-256 difficulty, and DB/cache replay; return (ok, code)."""
        clean_nonce = str(pow_nonce or "").strip()
        if (
            not challenge_id
            or not prefix
            or not signature
            or not clean_nonce
            or len(clean_nonce) > 64
        ):
            return False, "POW_MISSING"

        try:
            exp_int = int(expires_at)
            diff_int = int(difficulty)
        except (TypeError, ValueError):
            return False, "POW_BAD_SIGNATURE"

        expected_sig = self._sign_challenge(str(challenge_id), str(prefix), diff_int, exp_int)
        if diff_int < int(self.settings.pow_difficulty) or not hmac.compare_digest(
            expected_sig, str(signature)
        ):
            return False, "POW_BAD_SIGNATURE"

        now = int(time.time())
        if now > exp_int:
            return False, "POW_EXPIRED"

        digest = hashlib.sha256(f"{prefix}:{clean_nonce}".encode("utf-8")).digest()
        if not _has_leading_zero_bits(digest, diff_int):
            return False, "POW_INVALID_NONCE"

        replay_key = f"pow:{challenge_id}"
        if replay_key in self._used_challenges:
            return False, "POW_REPLAYED"

        remaining_ttl = max(1.0, float(exp_int - now))
        if self.db is not None:
            try:
                with self.db.transaction() as conn:
                    now_mono = time.monotonic()
                    if (now_mono - self._last_pow_cleanup) >= 60.0:
                        self._last_pow_cleanup = now_mono
                        conn.execute(
                            "DELETE FROM pow_used_challenges WHERE expires_at < ?",
                            (datetime.now(timezone.utc).isoformat(),),
                        )
                    cur = conn.execute(
                        """
                        INSERT INTO pow_used_challenges (challenge_id, expires_at)
                        VALUES (?, ?)
                        ON CONFLICT (challenge_id) DO NOTHING
                        """,
                        (
                            str(challenge_id),
                            datetime.fromtimestamp(exp_int, tz=timezone.utc).isoformat(),
                        ),
                    )
                    if int(getattr(cur, "rowcount", 0) or 0) == 0:
                        self._used_challenges.set(replay_key, True, ttl_seconds=remaining_ttl)
                        return False, "POW_REPLAYED"
            except Exception as exc:
                if self.settings.is_prod:
                    logger.error(
                        json.dumps(
                            {
                                "event": "pow_replay_db_unavailable",
                                "error_type": type(exc).__name__,
                                "error": str(exc),
                            }
                        )
                    )
                    return False, "POW_UNAVAILABLE"
                logger.warning(
                    json.dumps(
                        {
                            "event": "pow_replay_db_fallback",
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        }
                    )
                )

        self._used_challenges.set(replay_key, True, ttl_seconds=remaining_ttl)
        return True, "OK"

    def verify_pow(
        self,
        *,
        challenge_id: str,
        prefix: str,
        difficulty: int,
        expires_at: int,
        signature: str,
        pow_nonce: str,
    ) -> bool:
        """Verify HMAC signature, expiration, SHA-256 leading-zero difficulty, and one-time replay."""
        ok, _ = self.verify_pow_detailed(
            challenge_id=challenge_id,
            prefix=prefix,
            difficulty=difficulty,
            expires_at=expires_at,
            signature=signature,
            pow_nonce=pow_nonce,
        )
        return ok

    def verify_turnstile_detailed(
        self, token: str, remote_ip: Optional[str] = None
    ) -> tuple[bool, str]:
        """Verify a Cloudflare Turnstile response token via pooled keep-alive client."""
        secret = (self.settings.turnstile_secret_key or "").strip()
        clean_token = (token or "").strip()
        if not secret or not clean_token:
            return False, "TURNSTILE_FAILED"

        if time.monotonic() < self._ts_open_until:
            return False, "TURNSTILE_FAILED"

        form_data: dict[str, str] = {"secret": secret, "response": clean_token}
        if remote_ip and remote_ip != "unknown":
            form_data["remoteip"] = remote_ip

        url = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
        with time_phase("ts"):
            try:
                client = self._get_turnstile_client()
                if client is not None:
                    resp = client.post(url, data=form_data)
                    raw_bytes = resp.content
                else:
                    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
                    req = urllib.request.Request(
                        url,
                        data=encoded,
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2.5) as ur:
                        raw_bytes = ur.read()
                body = _fast_loads(raw_bytes)
                with self._ts_lock:
                    self._ts_failures = 0
                    self._ts_open_until = 0.0
                if bool(body.get("success")):
                    return True, "OK"
                error_codes = body.get("error-codes") or []
                logger.warning(
                    json.dumps(
                        {
                            "event": "turnstile_verify_failed",
                            "error_codes": list(error_codes)
                            if isinstance(error_codes, (list, tuple))
                            else [str(error_codes)],
                        }
                    )
                )
                return False, "TURNSTILE_FAILED"
            except Exception as exc:
                with self._ts_lock:
                    self._ts_failures += 1
                    if self._ts_failures >= 5:
                        self._ts_open_until = time.monotonic() + 10.0
                logger.warning(
                    json.dumps(
                        {
                            "event": "turnstile_verify_error",
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        }
                    )
                )
                return False, "TURNSTILE_FAILED"

    def verify_turnstile(self, token: str, remote_ip: Optional[str] = None) -> bool:
        """Verify a Cloudflare Turnstile response token via siteverify."""
        ok, _ = self.verify_turnstile_detailed(token, remote_ip=remote_ip)
        return ok

    def verify_turnstile_or_pow(
        self,
        *,
        turnstile_token: Optional[str] = None,
        challenge_token: Optional[str] = None,
        pow_challenge: Optional[dict[str, Any]] = None,
        pow_nonce: Optional[str] = None,
        remote_ip: Optional[str] = None,
        raise_on_failure: bool = False,
    ) -> bool:
        """Verify Turnstile or stateless SHA-256 PoW (honoring test-mode bypass only outside prod)."""
        if self.settings.disable_challenge_for_tests and not self.settings.is_prod:
            return True

        has_nonce = bool((pow_nonce or "").strip())
        failure_code: Optional[str] = None

        # 1. Try Cloudflare Turnstile if configured and a Turnstile token was supplied
        has_explicit_ts = bool((turnstile_token or "").strip())
        unpacked_ct = self.unpack_challenge_token(challenge_token) if challenge_token else None
        has_implicit_ts = (
            not has_explicit_ts
            and bool((challenge_token or "").strip())
            and not has_nonce
            and unpacked_ct is None
        )
        if self.settings.turnstile_secret_key and (has_explicit_ts or has_implicit_ts):
            ts_token = turnstile_token if has_explicit_ts else challenge_token
            ts_ok, ts_code = self.verify_turnstile_detailed(ts_token or "", remote_ip=remote_ip)
            if ts_ok:
                return True
            if raise_on_failure:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": ts_code,
                        "message": self._CHALLENGE_ERROR_MESSAGES.get(
                            ts_code, "Human verification or Proof-of-Work challenge failed"
                        ),
                    },
                )
            return False

        # 2. Try stateless SHA-256 PoW fallback
        challenge_data = pow_challenge
        if challenge_data is None and challenge_token:
            challenge_data = unpacked_ct

        if challenge_data is not None or unpacked_ct is not None or has_nonce:
            if (
                not isinstance(challenge_data, dict)
                or not has_nonce
                or not {"challenge_id", "prefix", "difficulty", "expires_at", "signature"}
                <= challenge_data.keys()
            ):
                if failure_code != "TURNSTILE_FAILED":
                    failure_code = "POW_MISSING"
            else:
                pow_ok, pow_code = self.verify_pow_detailed(
                    challenge_id=str(challenge_data["challenge_id"]),
                    prefix=str(challenge_data["prefix"]),
                    difficulty=challenge_data["difficulty"],
                    expires_at=challenge_data["expires_at"],
                    signature=str(challenge_data["signature"]),
                    pow_nonce=str(pow_nonce),
                )
                if pow_ok:
                    return True
                failure_code = pow_code

        if failure_code is None:
            failure_code = "POW_MISSING"

        if raise_on_failure:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": failure_code,
                    "message": self._CHALLENGE_ERROR_MESSAGES.get(
                        failure_code, "Human verification or Proof-of-Work challenge failed"
                    ),
                },
            )
        return False


def _get_request_id(request: Request) -> str:
    req_id = getattr(request.state, "request_id", None)
    if req_id:
        return str(req_id)
    return _sanitize_request_id(request.headers.get("x-request-id"))


def install_error_handlers(app: FastAPI) -> None:
    """Register structured JSON exception handlers without leaking internal details."""

    def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id = _get_request_id(request)
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            code = str(exc.detail["code"])
            message = str(exc.detail.get("message") or "Request failed")
        else:
            code = _HTTP_ERROR_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
            message = str(exc.detail) if exc.detail else "Request failed"
        headers = dict(exc.headers or {})
        headers["X-Request-Id"] = request_id
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code, message, request_id),
            headers=headers,
        )

    @app.exception_handler(HTTPException)
    async def handle_fastapi_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        return _http_exception_handler(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def handle_starlette_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        request_id = _get_request_id(request)
        errors = exc.errors()
        if errors:
            first = errors[0]
            loc_parts = [str(part) for part in first.get("loc", ()) if part != "body"]
            loc_str = ".".join(loc_parts)
            msg = str(first.get("msg") or "Invalid request payload")
            message = f"{loc_str}: {msg}" if loc_str else msg
        else:
            message = "Invalid request payload"
        return JSONResponse(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            content=error_envelope("VALIDATION_ERROR", message, request_id),
            headers={"X-Request-Id": request_id},
        )

    @app.exception_handler(RateLimitExceeded)
    async def handle_rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
        request_id = _get_request_id(request)
        retry_after_val = getattr(exc, "retry_after", None)
        if retry_after_val is None:
            limit_obj = getattr(exc, "limit", None)
            inner_limit = getattr(limit_obj, "limit", None) if limit_obj is not None else None
            get_expiry = getattr(inner_limit, "get_expiry", None) if inner_limit is not None else None
            if callable(get_expiry):
                try:
                    expiry = int(get_expiry())
                    if expiry > 0:
                        retry_after_val = expiry
                except (TypeError, ValueError):
                    retry_after_val = None
        retry_after = str(retry_after_val) if retry_after_val is not None else "60"
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content=error_envelope("RATE_LIMITED", "Too many requests. Please retry shortly.", request_id),
            headers={"Retry-After": str(retry_after), "X-Request-Id": request_id},
        )

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        request_id = _get_request_id(request)
        logger.error(
            json.dumps(
                {
                    "event": "unhandled_exception",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "exc_type": type(exc).__name__,
                }
            ),
            exc_info=True,
        )
        headers = {
            "X-Request-Id": request_id,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": _DEFAULT_CSP,
        }
        if request.url.path.startswith("/api/"):
            headers["Cache-Control"] = "no-store"
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_envelope("INTERNAL_ERROR", "An unexpected internal error occurred.", request_id),
            headers=headers,
        )


@dataclass(frozen=True)
class IdempotencyReplay:
    """Cached response returned when an identical idempotent request is replayed."""

    status_code: int
    response_body: Any


class IdempotencyService:
    """DB-backed idempotency manager validating `(actor_key, endpoint, key)` + payload hash."""

    def __init__(self, default_ttl_seconds: int = 86400, cleanup_interval_seconds: float = 60.0) -> None:
        self.default_ttl_seconds = max(60, int(default_ttl_seconds))
        self.cleanup_interval_seconds = max(1.0, float(cleanup_interval_seconds))
        self._last_cleanup_monotonic = 0.0

    @staticmethod
    def compute_payload_hash(payload: Any) -> str:
        """Compute deterministic SHA-256 hex digest of a request payload."""
        if isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        elif isinstance(payload, str):
            raw = payload.encode("utf-8")
        else:
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _parse_expires_at(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    @staticmethod
    def _decode_response_json(raw: Any) -> Any:
        if isinstance(raw, str):
            return json.loads(raw)
        return raw

    def check(
        self,
        conn: DBConnection,
        *,
        actor_key: str,
        endpoint: str,
        key: str,
        payload_hash: str,
    ) -> Optional[IdempotencyReplay]:
        """Return replayed response if valid, or raise 409 IDEMPOTENCY_CONFLICT on payload mismatch."""
        clean_actor = str(actor_key).strip()
        clean_endpoint = str(endpoint).strip()
        clean_key = str(key).strip()
        row = conn.fetchone_for_update(
            """
            SELECT payload_hash, status_code, response_json, expires_at
            FROM idempotency_keys
            WHERE actor_key = ? AND endpoint = ? AND key = ?
            """,
            (clean_actor, clean_endpoint, clean_key),
        )
        if row is None:
            return None

        now = datetime.now(timezone.utc)
        if self._parse_expires_at(row["expires_at"]) <= now:
            conn.execute(
                "DELETE FROM idempotency_keys WHERE actor_key = ? AND endpoint = ? AND key = ?",
                (clean_actor, clean_endpoint, clean_key),
            )
            return None

        if not hmac.compare_digest(str(row["payload_hash"]), str(payload_hash)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "IDEMPOTENCY_CONFLICT",
                    "message": "Idempotency-Key was already used with a different request payload",
                },
            )

        return IdempotencyReplay(
            status_code=int(row["status_code"]),
            response_body=self._decode_response_json(row["response_json"]),
        )

    def save(
        self,
        conn: DBConnection,
        *,
        actor_key: str,
        endpoint: str,
        key: str,
        payload_hash: str,
        status_code: int,
        response_body: Any,
        ttl_seconds: Optional[int] = None,
    ) -> Optional[IdempotencyReplay]:
        """Persist idempotent outcome atomically; returns winning replay if a concurrent race occurred."""
        clean_actor = str(actor_key).strip()
        clean_endpoint = str(endpoint).strip()
        clean_key = str(key).strip()
        now_mono = time.monotonic()
        if (now_mono - self._last_cleanup_monotonic) >= self.cleanup_interval_seconds:
            self._last_cleanup_monotonic = now_mono
            cutoff_iso = datetime.now(timezone.utc).isoformat()
            try:
                with conn.savepoint():
                    conn.execute("DELETE FROM idempotency_keys WHERE expires_at < ?", (cutoff_iso,))
            except Exception:
                pass
        ttl = self.default_ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()
        response_str = json.dumps(response_body, sort_keys=True, default=str)

        try:
            with conn.savepoint():
                conn.execute(
                    """
                    INSERT INTO idempotency_keys (
                        actor_key, endpoint, key, payload_hash, status_code, response_json, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_actor,
                        clean_endpoint,
                        clean_key,
                        payload_hash,
                        int(status_code),
                        response_str,
                        expires_at,
                    ),
                )
            return None
        except DuplicateRecordError:
            replay = self.check(
                conn,
                actor_key=clean_actor,
                endpoint=clean_endpoint,
                key=clean_key,
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    actor_key, endpoint, key, payload_hash, status_code, response_json, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_actor,
                    clean_endpoint,
                    clean_key,
                    payload_hash,
                    int(status_code),
                    response_str,
                    expires_at,
                ),
            )
            return None

    def execute(
        self,
        db: Database,
        *,
        actor_key: str,
        endpoint: str,
        key: str,
        payload: Any,
        handler: Callable[[DBConnection], tuple[int, Any]],
        ttl_seconds: Optional[int] = None,
    ) -> tuple[int, Any, bool]:
        """Run `handler(conn)` inside a DB transaction with atomic idempotency check & persistence."""
        payload_hash = self.compute_payload_hash(payload)
        with db.transaction() as conn:
            replay = self.check(
                conn,
                actor_key=actor_key,
                endpoint=endpoint,
                key=key,
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay.status_code, replay.response_body, True

            status_code, response_body = handler(conn)
            raced = self.save(
                conn,
                actor_key=actor_key,
                endpoint=endpoint,
                key=key,
                payload_hash=payload_hash,
                status_code=status_code,
                response_body=response_body,
                ttl_seconds=ttl_seconds,
            )
            if raced is not None:
                return raced.status_code, raced.response_body, True
            return status_code, response_body, False
