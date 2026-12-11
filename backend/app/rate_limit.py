"""SlowAPI rate limiting for Envision.

Per-route limits are declared with ``@limiter.limit(...)``. A default limit for
all ``/api/`` traffic is applied by :class:`APIRateLimitMiddleware`.

Storage is in-memory by default (correct for a single instance). Set
``RATE_LIMIT_STORAGE_URI`` to a Redis URL for multi-instance deployments.
"""

import os

from slowapi import Limiter
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from starlette.requests import Request
from starlette.responses import Response


def _storage_uri() -> str:
    return os.getenv("RATE_LIMIT_STORAGE_URI", "memory://").strip() or "memory://"


def _default_limit() -> str:
    requests = os.getenv("RATE_LIMIT_REQUESTS", "120")
    window = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
    if window == 60:
        return f"{requests}/minute"
    return f"{requests}/{window} seconds"


limiter = Limiter(
    key_func=get_remote_address,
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
