"""SlowAPI rate limiting for Envision with proxy-safe IP & user-aware keys.

Supports:
- Vercel -> Render proxy headers (`X-Vercel-Forwarded-For`)
- Cloudflare / Render edge headers (`CF-Connecting-IP`)
- Rightmost-IP `X-Forwarded-For` parsing (resistant to leftmost header spoofing)
- Per-user keying (`user:<id>`) for authenticated routes so CGNAT/campus Wi-Fi
  users do not share one bucket
- Per-IP+email keying for `/api/v1/auth/login` so one wrong-password user on
  mobile CGNAT cannot lock out other students on the same carrier IP.
"""

import ipaddress
import os
from typing import Optional

from slowapi import Limiter
from slowapi.middleware import SlowAPIMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .config import get_settings
from .security import decode_access_token


def _storage_uri() -> str:
    return os.getenv("RATE_LIMIT_STORAGE_URI", "memory://").strip() or "memory://"


def _default_limit() -> str:
    requests = os.getenv("RATE_LIMIT_REQUESTS", "3000")
    window = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    if window == 60:
        return f"{requests}/minute"
    return f"{requests}/{window} seconds"


def _is_valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _is_private_or_loopback(value: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(value)
        return ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
    except ValueError:
        return True


def get_real_client_ip(request: Request) -> str:
    """Extract the client IP safely behind Vercel/Cloudflare/Render proxies."""
    # 1. Vercel edge proxy sets X-Vercel-Forwarded-For when forwarding /api/* to Render
    vercel_ip = (request.headers.get("x-vercel-forwarded-for") or "").split(",")[0].strip()
    if vercel_ip and _is_valid_ip(vercel_ip):
        return vercel_ip

    # 2. Cloudflare / Render edge sets CF-Connecting-IP
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip and _is_valid_ip(cf_ip):
        return cf_ip

    # 3. X-Forwarded-For: take the rightmost non-private IP (ignores spoofed leftmost values)
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        parts = [p.strip() for p in xff.split(",") if _is_valid_ip(p.strip())]
        for candidate in reversed(parts):
            if not _is_private_or_loopback(candidate):
                return candidate
        if parts:
            return parts[-1]

    # 4. Direct socket IP
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def get_rate_limit_key(request: Request) -> str:
    """Key authenticated requests by verified user ID, falling back to real client IP."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        if token:
            try:
                settings = getattr(request.app.state, "settings", None) or get_settings()
                payload = decode_access_token(token, settings)
                sub = payload.get("sub")
                if sub:
                    return f"user:{sub}"
            except Exception:
                pass
    return f"ip:{get_real_client_ip(request)}"


def get_login_rate_limit_key(request: Request) -> str:
    """Key login attempts by real IP + normalized email (if provided via state/header) or IP."""
    ip = get_real_client_ip(request)
    subject: Optional[str] = getattr(request.state, "rate_limit_subject", None)
    if subject:
        return f"login:{ip}:{subject}"
    return f"login:{ip}"


limiter = Limiter(
    key_func=get_rate_limit_key,
    default_limits=[_default_limit()],
    storage_uri=_storage_uri(),
)


class APIRateLimitMiddleware(SlowAPIMiddleware):
    """Apply the default limit to API traffic only.

    Static assets and HTML pages must not consume the API budget of a shared
    campus NAT address.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        return await super().dispatch(request, call_next)
