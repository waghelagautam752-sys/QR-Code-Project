"""Bounded anti-flood rate limiting and SlowAPI integration for Envision."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from functools import lru_cache
import ipaddress
import json
import logging
import math
import os
import threading
import time
from typing import Any, Mapping, Optional, Sequence, Union

from slowapi import Limiter
from slowapi.middleware import SlowAPIMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("envision.rate_limit")

HEALTH_EXEMPT_PATHS = frozenset({"/api/health", "/api/v1/health"})
_STRICT_AUTH_PATHS = frozenset(
    {
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/request-otp",
        "/api/auth/verify-otp",
        "/api/v1/auth/login",
        "/api/v1/auth/register",
        "/api/v1/auth/request-otp",
        "/api/v1/auth/verify-otp",
    }
)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


@lru_cache(maxsize=64)
def _parse_trusted_networks_cached(
    trusted_proxies: tuple[str, ...],
) -> tuple[bool, tuple[Union[ipaddress.IPv4Network, ipaddress.IPv6Network], ...]]:
    trust_all = False
    networks: list[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]] = []
    for raw in trusted_proxies:
        item = str(raw).strip()
        if not item:
            continue
        if item == "*":
            trust_all = True
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning(json.dumps({"event": "invalid_trusted_proxy_entry", "entry": item}))
    return trust_all, tuple(networks)


def _parse_trusted_networks(
    trusted_proxies: Sequence[str],
) -> tuple[bool, tuple[Union[ipaddress.IPv4Network, ipaddress.IPv6Network], ...]]:
    return _parse_trusted_networks_cached(tuple(str(p) for p in trusted_proxies))


@lru_cache(maxsize=2048)
def _is_valid_ip(candidate: str) -> Optional[str]:
    clean = candidate.strip()
    if not clean:
        return None
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError:
        return None


def _is_ip_trusted(
    ip_str: str,
    trust_all: bool,
    networks: Sequence[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]],
) -> bool:
    if trust_all:
        return True
    if not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _extract_peer_ip(request_or_scope: Union[Request, Mapping[str, Any]]) -> str:
    if isinstance(request_or_scope, Mapping):
        client = request_or_scope.get("client")
        return str(client[0]) if client and len(client) >= 1 and client[0] else "127.0.0.1"
    return request_or_scope.client.host if request_or_scope.client else "127.0.0.1"


def _extract_headers(request_or_scope: Union[Request, Mapping[str, Any]]) -> dict[str, str]:
    if isinstance(request_or_scope, Mapping):
        headers_map: dict[str, str] = {}
        for k, v in request_or_scope.get("headers") or ():
            key = k.decode("latin-1").lower() if isinstance(k, (bytes, bytearray)) else str(k).lower()
            val = v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v)
            if key in headers_map:
                headers_map[key] = f"{headers_map[key]}, {val}"
            else:
                headers_map[key] = val
        return headers_map
    return {k.lower(): v for k, v in request_or_scope.headers.items()}


def _extract_peer_and_headers(
    request_or_scope: Union[Request, Mapping[str, Any]],
) -> tuple[str, dict[str, str]]:
    return _extract_peer_ip(request_or_scope), _extract_headers(request_or_scope)


def _resolve_trusted_proxies_from_request(
    request_or_scope: Union[Request, Mapping[str, Any]],
    trusted_proxies: Optional[Sequence[str]],
) -> tuple[str, ...]:
    if trusted_proxies is not None:
        return tuple(trusted_proxies)
    if not isinstance(request_or_scope, Mapping):
        app = request_or_scope.scope.get("app")
        state = getattr(app, "state", None) if app is not None else None
        settings = getattr(state, "settings", None) if state is not None else None
        if settings is not None:
            return tuple(getattr(settings, "trusted_proxies", ()) or ())
    raw_env = os.getenv("TRUSTED_PROXIES", "").strip()
    if not raw_env:
        return ()
    return tuple(part.strip() for part in raw_env.split(",") if part.strip())


def _is_vercel_runtime() -> bool:
    raw = os.getenv("VERCEL", "").strip().lower()
    return raw in {"1", "true", "yes", "on"} or bool(os.getenv("VERCEL_ENV", "").strip())


def _is_render_runtime() -> bool:
    raw = os.getenv("RENDER", "").strip().lower()
    return raw in {"1", "true", "yes", "on"} or bool(os.getenv("RENDER_SERVICE_ID", "").strip())


_PRIVATE_PROXY_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


@lru_cache(maxsize=2048)
def _is_private_or_loopback(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        return any(addr in net for net in _PRIVATE_PROXY_NETWORKS)
    except ValueError:
        return False


def is_trusted_proxy_request(
    request_or_scope: Union[Request, Mapping[str, Any]],
    trusted_proxies: Optional[Sequence[str]] = None,
    *,
    allow_testclient: bool = False,
) -> bool:
    """Return True when the direct peer is Vercel, in `trusted_proxies`, or a private/loopback proxy."""
    if _is_vercel_runtime():
        return True
    raw_peer = _extract_peer_ip(request_or_scope)
    peer_ip = _is_valid_ip(raw_peer) or "unknown"
    proxies = _resolve_trusted_proxies_from_request(request_or_scope, trusted_proxies)
    if proxies:
        trust_all, networks = _parse_trusted_networks(proxies)
        if _is_ip_trusted(peer_ip, trust_all, networks):
            return True
        if _is_render_runtime() and _is_private_or_loopback(peer_ip):
            return True
        return False
    if _is_private_or_loopback(peer_ip):
        return True
    return bool(allow_testclient and raw_peer == "testclient")


def get_client_ip(
    request_or_scope: Union[Request, Mapping[str, Any]],
    trusted_proxies: Optional[Sequence[str]] = None,
) -> str:
    """Resolve client IP safely for Vercel -> Render without trusting untrusted direct peers."""
    peer_ip = _is_valid_ip(_extract_peer_ip(request_or_scope)) or "unknown"
    proxies = _resolve_trusted_proxies_from_request(request_or_scope, trusted_proxies)

    if proxies:
        is_vercel = _is_vercel_runtime()
        is_render = _is_render_runtime()
        trust_all, networks = _parse_trusted_networks(proxies)
        is_peer_trusted = (
            _is_ip_trusted(peer_ip, trust_all, networks)
            or (is_render and _is_private_or_loopback(peer_ip))
            or is_vercel
        )
        if not is_peer_trusted:
            return peer_ip

        def _is_trusted_hop(hop_ip: str) -> bool:
            return _is_ip_trusted(hop_ip, trust_all, networks) or (
                is_render and _is_private_or_loopback(hop_ip)
            )
    else:
        if not _is_private_or_loopback(peer_ip) and not _is_vercel_runtime():
            return peer_ip
        _is_trusted_hop = _is_private_or_loopback

    headers = _extract_headers(request_or_scope)

    # Behind Vercel -> Render (or Vercel serverless), prefer first valid IP in x-vercel-forwarded-for.
    xvff = headers.get("x-vercel-forwarded-for", "")
    if xvff:
        for part in xvff.split(","):
            hdr_ip = _is_valid_ip(part)
            if hdr_ip is not None:
                return hdr_ip

    xff = headers.get("x-forwarded-for", "")
    if xff:
        chain = [part.strip() for part in xff.split(",") if part.strip()]
        for raw_hop in reversed(chain):
            hop_ip = _is_valid_ip(raw_hop)
            if hop_ip is None:
                return peer_ip
            if not _is_trusted_hop(hop_ip):
                return hop_ip
        first_hop = _is_valid_ip(chain[0]) if chain else None
        if first_hop:
            return first_hop

    for header_name in ("cf-connecting-ip", "x-real-ip"):
        raw_hdr = headers.get(header_name, "")
        hdr_ip = _is_valid_ip(raw_hdr)
        if hdr_ip is not None:
            return hdr_ip

    return peer_ip


def get_composite_rate_key(
    request: Request,
    trusted_proxies: Optional[Sequence[str]] = None,
    subject_key: Optional[str] = None,
) -> str:
    """Build a campus-NAT-safe composite key (`ip` or `ip:subject`)."""
    ip = get_client_ip(request, trusted_proxies=trusted_proxies)
    subj = subject_key
    if not subj:
        subj = getattr(request.state, "rate_limit_subject", None)
    if subj:
        clean_subj = str(subj).strip().lower()[:128]
        if clean_subj:
            return f"{ip}:{clean_subj}"
    return ip


def _slowapi_key_func(request: Request) -> str:
    return get_composite_rate_key(request)


def _storage_uri() -> str:
    explicit = os.getenv("RATE_LIMIT_STORAGE_URI", "").strip()
    if explicit:
        return explicit
    if not os.getenv("PYTEST_CURRENT_TEST"):
        redis_fallback = (
            os.getenv("REDIS_URL", "").strip()
            or os.getenv("KV_URL", "").strip()
            or os.getenv("UPSTASH_REDIS_URL", "").strip()
        )
        if redis_fallback:
            return redis_fallback
    return "memory://"


def _default_limit() -> str:
    requests = _env_int("RATE_LIMIT_REQUESTS", 120, minimum=1)
    window = _env_int("RATE_LIMIT_WINDOW_SECONDS", 60, minimum=1)
    if window == 60:
        return f"{requests}/minute"
    return f"{requests}/{window} seconds"


class _NoConflictLimiter(Limiter):
    """SlowAPI Limiter that delegates enforcement to EdgeShieldMiddleware when active."""

    def _check_request_limit(
        self,
        request: Request,
        endpoint_func: Optional[Any],
        in_middleware: bool = True,
    ) -> None:
        if getattr(request.state, "edge_shield_active", False):
            request.state.view_rate_limit = None
            request.state._rate_limiting_complete = True
            return
        super()._check_request_limit(request, endpoint_func, in_middleware=in_middleware)


limiter = _NoConflictLimiter(
    key_func=_slowapi_key_func,
    default_limits=[_default_limit()],
    storage_uri=_storage_uri(),
    swallow_errors=True,
)


class APIRateLimitMiddleware(SlowAPIMiddleware):
    """Apply SlowAPI default limit only when EdgeShieldMiddleware is not active."""

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if not path.startswith("/api/") or path in HEALTH_EXEMPT_PATHS:
            return await call_next(request)
        if getattr(request.state, "edge_shield_active", False):
            return await call_next(request)
        return await super().dispatch(request, call_next)


@dataclass(frozen=True)
class ShieldRule:
    """Configuration for a token-bucket + sliding-window rate limit tier."""

    name: str
    max_requests: int
    window_seconds: float
    burst_capacity: Optional[int] = None

    @property
    def capacity(self) -> int:
        return self.max_requests if self.burst_capacity is None else max(1, self.burst_capacity)

    @property
    def refill_rate_per_sec(self) -> float:
        return float(self.capacity) / max(0.1, float(self.window_seconds))


@dataclass(frozen=True)
class ShieldDecision:
    """Result of evaluating an incoming request or target cooldown."""

    allowed: bool
    status_code: int = 200
    retry_after: int = 0
    rule: str = "allowed"
    reason: str = ""
    banned: bool = False


@dataclass
class _TokenBucketEntry:
    tokens: float
    last_refill: float


class BoundedTokenBucketShield:
    """Thread-safe LRU-bounded multi-tier token bucket, sliding window, and IP ban shield.

    Every internal map is strictly capped via OrderedDict LRU eviction so spoofed-IP
    floods at 1,000+ req/s remain O(1) memory and cannot OOM the ASGI worker.
    """

    def __init__(
        self,
        max_keys: int = 20000,
        max_target_keys: int = 10000,
        global_requests: Optional[int] = None,
        global_window_seconds: Optional[float] = None,
        general_requests: Optional[int] = None,
        general_window_seconds: Optional[float] = None,
        auth_requests: Optional[int] = None,
        auth_window_seconds: Optional[float] = None,
        nat_ip_requests: Optional[int] = None,
        nat_ip_window_seconds: Optional[float] = None,
        ban_strike_threshold: Optional[int] = None,
        ban_strike_window_seconds: Optional[float] = None,
        ban_ttl_seconds: Optional[float] = None,
        enable_ip_ban: Optional[bool] = None,
        health_paths: Sequence[str] = tuple(HEALTH_EXEMPT_PATHS),
        enabled: bool = True,
    ) -> None:
        if max_keys < 16:
            raise ValueError("max_keys must be >= 16")
        if max_target_keys < 16:
            raise ValueError("max_target_keys must be >= 16")

        self.max_keys = int(max_keys)
        self.max_target_keys = int(max_target_keys)
        self.enabled = bool(enabled)
        self.health_paths = frozenset(health_paths)

        self.global_rule = ShieldRule(
            name="global_burst",
            max_requests=(
                int(global_requests)
                if global_requests is not None
                else _env_int("SHIELD_GLOBAL_MAX_REQUESTS", 600, minimum=10)
            ),
            window_seconds=(
                float(global_window_seconds)
                if global_window_seconds is not None
                else _env_float("SHIELD_GLOBAL_WINDOW_SECONDS", 10.0, minimum=1.0)
            ),
        )
        self.general_rule = ShieldRule(
            name="api_general_ip",
            max_requests=(
                int(general_requests)
                if general_requests is not None
                else _env_int("SHIELD_GENERAL_REQUESTS", 120, minimum=1)
            ),
            window_seconds=(
                float(general_window_seconds)
                if general_window_seconds is not None
                else _env_float("SHIELD_GENERAL_WINDOW_SECONDS", 10.0, minimum=1.0)
            ),
        )
        self.auth_rule = ShieldRule(
            name="auth_strict_ip",
            max_requests=(
                int(auth_requests)
                if auth_requests is not None
                else _env_int("SHIELD_AUTH_REQUESTS", 5, minimum=1)
            ),
            window_seconds=(
                float(auth_window_seconds)
                if auth_window_seconds is not None
                else _env_float("SHIELD_AUTH_WINDOW_SECONDS", 60.0, minimum=1.0)
            ),
        )
        self.nat_ip_rule: Optional[ShieldRule] = (
            ShieldRule(
                name="nat_ip_burst",
                max_requests=max(1, int(nat_ip_requests)),
                window_seconds=max(1.0, float(nat_ip_window_seconds or 60.0)),
            )
            if nat_ip_requests is not None
            else None
        )

        self.ban_strike_threshold = (
            max(1, int(ban_strike_threshold))
            if ban_strike_threshold is not None
            else _env_int("SHIELD_BAN_STRIKE_THRESHOLD", 5, minimum=1)
        )
        self.ban_strike_window_seconds = (
            max(1.0, float(ban_strike_window_seconds))
            if ban_strike_window_seconds is not None
            else _env_float("SHIELD_BAN_STRIKE_WINDOW_SECONDS", 10.0, minimum=1.0)
        )
        self.ban_ttl_seconds = (
            max(1.0, float(ban_ttl_seconds))
            if ban_ttl_seconds is not None
            else _env_float("SHIELD_BAN_TTL_SECONDS", 60.0, minimum=1.0)
        )
        self.enable_ip_ban = (
            bool(enable_ip_ban)
            if enable_ip_ban is not None
            else (ban_strike_threshold is not None)
        )

        self._lock = threading.RLock()
        self._buckets: OrderedDict[str, _TokenBucketEntry] = OrderedDict()
        self._windows: OrderedDict[str, deque[float]] = OrderedDict()
        self._strikes: OrderedDict[str, deque[float]] = OrderedDict()
        self._banned_ips: OrderedDict[str, float] = OrderedDict()
        self._target_cooldowns: OrderedDict[str, float] = OrderedDict()
        self._cache: Any = None

    def bind_cache(self, cache: Any) -> None:
        """Bind optional Redis-backed `CacheService` for cross-worker auth rate-limit sync."""
        with self._lock:
            self._cache = cache

    def _check_shared_auth_limit(self, auth_key: str) -> Optional[tuple[bool, int]]:
        cache = self._cache
        if cache is None or not getattr(cache, "is_redis_active", False):
            return None
        if not hasattr(cache, "incr_with_ttl"):
            return None
        try:
            window_s = max(1, int(math.ceil(self.auth_rule.window_seconds)))
            bucket_id = int(time.time()) // window_s
            redis_key = f"envision:rl:{auth_key}:{bucket_id}"
            count = int(cache.incr_with_ttl(redis_key, window_s + 2))
            if count > self.auth_rule.max_requests:
                retry_after = max(1, window_s - (int(time.time()) % window_s))
                return False, retry_after
            return True, 0
        except Exception:
            return None

    @classmethod
    def from_settings(cls, settings: Any, enabled: bool = True) -> "BoundedTokenBucketShield":
        """Build a shield instance honoring explicit Settings and environment overrides."""
        general_req = os.getenv("SHIELD_GENERAL_REQUESTS", "").strip()
        general_win = os.getenv("SHIELD_GENERAL_WINDOW_SECONDS", "").strip()
        if not general_req and settings is not None:
            general_req = str(getattr(settings, "rate_limit_requests", 120))
        if not general_win and settings is not None:
            # Default general window is 10s unless overridden, while honoring high test limits
            cfg_req = int(getattr(settings, "rate_limit_requests", 120))
            cfg_win = int(getattr(settings, "rate_limit_window_seconds", 60))
            general_win = str(10 if (cfg_req == 120 and cfg_win == 60) else cfg_win)

        is_vercel = _is_vercel_runtime()
        is_render = _is_render_runtime()
        is_prod = bool(settings is not None and getattr(settings, "is_prod", False))
        # Preserve strict brute-force limits in local/test, NAT-friendly on Vercel, and CGNAT-friendly on Render/prod.
        if is_vercel:
            default_auth_requests = 60
            default_ban_strikes = 25
        elif is_render or is_prod:
            default_auth_requests = 300
            default_ban_strikes = 100
        else:
            default_auth_requests = 5
            default_ban_strikes = 5
        auth_requests = _env_int("SHIELD_AUTH_REQUESTS", default_auth_requests, minimum=1)
        ban_strike_threshold = _env_int(
            "SHIELD_BAN_STRIKE_THRESHOLD", default_ban_strikes, minimum=1
        )
        nat_ip_raw = os.getenv("SHIELD_NAT_IP_REQUESTS", "").strip()
        if nat_ip_raw:
            nat_ip_requests: Optional[int] = _env_int("SHIELD_NAT_IP_REQUESTS", 2000, minimum=1)
        elif is_vercel or is_prod:
            nat_ip_requests = 2000
        else:
            nat_ip_requests = None
        nat_ip_window = _env_float("SHIELD_NAT_IP_WINDOW_SECONDS", 60.0, minimum=1.0)

        return cls(
            general_requests=max(1, int(general_req)) if general_req else 1000,
            general_window_seconds=max(1.0, float(general_win)) if general_win else 60.0,
            auth_requests=auth_requests,
            nat_ip_requests=nat_ip_requests,
            nat_ip_window_seconds=nat_ip_window,
            ban_strike_threshold=ban_strike_threshold,
            enable_ip_ban=False,
            enabled=enabled,
        )

    @staticmethod
    def _lru_put(store: OrderedDict[str, Any], key: str, value: Any, max_size: int) -> None:
        if key in store:
            store[key] = value
            store.move_to_end(key)
            return
        while len(store) >= max_size:
            store.popitem(last=False)
        store[key] = value

    @staticmethod
    def _normalize_path(path: str) -> str:
        if len(path) > 1 and path.endswith("/"):
            return path.rstrip("/")
        return path

    def _is_strict_auth_request(self, path: str, method: str) -> bool:
        if method.upper() not in {"POST", "PUT", "PATCH"}:
            return False
        norm = self._normalize_path(path)
        return norm in _STRICT_AUTH_PATHS

    def _consume_rule(self, bucket_key: str, rule: ShieldRule, now: float) -> tuple[bool, int]:
        # 1. Sliding window check
        window_q = self._windows.get(bucket_key)
        if window_q is None:
            window_q = deque()
        cutoff = now - rule.window_seconds
        while window_q and window_q[0] <= cutoff:
            window_q.popleft()

        # 2. Token bucket check
        bucket = self._buckets.get(bucket_key)
        if bucket is None:
            bucket = _TokenBucketEntry(tokens=float(rule.capacity), last_refill=now)
        else:
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(float(rule.capacity), bucket.tokens + elapsed * rule.refill_rate_per_sec)
            bucket.last_refill = now

        window_exceeded = len(window_q) >= rule.max_requests
        bucket_exceeded = bucket.tokens < 1.0

        if window_exceeded or bucket_exceeded:
            self._lru_put(self._windows, bucket_key, window_q, self.max_keys)
            self._lru_put(self._buckets, bucket_key, bucket, self.max_keys)
            wait_window = (window_q[0] + rule.window_seconds - now) if window_exceeded and window_q else 0.0
            wait_bucket = ((1.0 - bucket.tokens) / rule.refill_rate_per_sec) if bucket_exceeded else 0.0
            retry_after = max(1, int(math.ceil(max(wait_window, wait_bucket))))
            return False, retry_after

        window_q.append(now)
        bucket.tokens -= 1.0
        self._lru_put(self._windows, bucket_key, window_q, self.max_keys)
        self._lru_put(self._buckets, bucket_key, bucket, self.max_keys)
        return True, 0

    def _record_429_strike(self, ip: str, now: float) -> bool:
        strikes = self._strikes.get(ip)
        if strikes is None:
            strikes = deque()
        cutoff = now - self.ban_strike_window_seconds
        while strikes and strikes[0] <= cutoff:
            strikes.popleft()
        strikes.append(now)
        self._lru_put(self._strikes, ip, strikes, self.max_keys)

        if len(strikes) >= self.ban_strike_threshold:
            ban_until = now + self.ban_ttl_seconds
            self._lru_put(self._banned_ips, ip, ban_until, self.max_keys)
            self._strikes.pop(ip, None)
            logger.warning(
                json.dumps(
                    {
                        "event": "shield_ip_auto_banned",
                        "ip": ip,
                        "ban_ttl_seconds": self.ban_ttl_seconds,
                        "strike_threshold": self.ban_strike_threshold,
                    }
                )
            )
            return True
        return False

    def is_ip_banned(self, ip: str, now: Optional[float] = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        with self._lock:
            ban_until = self._banned_ips.get(ip)
            if ban_until is None:
                return False, 0
            if ts >= ban_until:
                self._banned_ips.pop(ip, None)
                return False, 0
            self._banned_ips.move_to_end(ip)
            return True, max(1, int(math.ceil(ban_until - ts)))

    def has_shared_auth_cache(self) -> bool:
        """Return True when a Redis-backed cache with `incr_with_ttl` is bound and active."""
        cache = self._cache
        return bool(
            cache is not None
            and getattr(cache, "is_redis_active", False)
            and hasattr(cache, "incr_with_ttl")
        )

    def _build_auth_key(self, clean_ip: str, subject_key: Optional[str]) -> str:
        if subject_key:
            clean_subj = subject_key.strip().lower()[:64]
            if clean_subj:
                if clean_subj.startswith("ip:"):
                    return clean_subj
                return f"ip:{clean_ip}:{clean_subj}"
        return f"auth:{clean_ip}"

    def check_request_local(
        self,
        ip: str,
        path: str,
        method: str = "GET",
        subject_key: Optional[str] = None,
        now: Optional[float] = None,
    ) -> tuple[ShieldDecision, Optional[str]]:
        """Evaluate local in-memory L1 rules and return `(decision, shared_auth_key)`."""
        if not self.enabled:
            return ShieldDecision(allowed=True), None

        norm_path = self._normalize_path(path)
        if norm_path in self.health_paths:
            return ShieldDecision(allowed=True, rule="health_exempt"), None

        ts = time.monotonic() if now is None else float(now)
        clean_ip = (ip or "unknown").strip() or "unknown"
        clean_subj = subject_key.strip().lower()[:128] if subject_key else ""
        is_user_subject = clean_subj.startswith("user:")
        auth_key_to_sync: Optional[str] = None

        with self._lock:
            if self.enable_ip_ban:
                banned, ban_retry = self.is_ip_banned(clean_ip, now=ts)
                if banned:
                    return (
                        ShieldDecision(
                            allowed=False,
                            status_code=429,
                            retry_after=ban_retry,
                            rule="ip_temp_ban",
                            reason="IP temporarily banned after repeated rate-limit violations",
                            banned=True,
                        ),
                        None,
                    )

            # Auth / OTP strict tier (checked before global burst so rejected floods never starve legit users)
            if self._is_strict_auth_request(norm_path, method):
                if self.enable_ip_ban:
                    ip_auth_ok, ip_auth_retry = self._consume_rule(f"auth:{clean_ip}", self.auth_rule, ts)
                    if not ip_auth_ok:
                        just_banned = self._record_429_strike(clean_ip, ts)
                        return (
                            ShieldDecision(
                                allowed=False,
                                status_code=429,
                                retry_after=int(math.ceil(self.ban_ttl_seconds)) if just_banned else ip_auth_retry,
                                rule=self.auth_rule.name,
                                reason="Too many authentication attempts",
                                banned=just_banned,
                            ),
                            None,
                        )
                auth_key = self._build_auth_key(clean_ip, clean_subj or None)
                if not (self.enable_ip_ban and auth_key == f"auth:{clean_ip}"):
                    auth_ok, auth_retry = self._consume_rule(auth_key, self.auth_rule, ts)
                    if not auth_ok:
                        just_banned = self._record_429_strike(clean_ip, ts) if self.enable_ip_ban else False
                        return (
                            ShieldDecision(
                                allowed=False,
                                status_code=429,
                                retry_after=int(math.ceil(self.ban_ttl_seconds)) if just_banned else auth_retry,
                                rule=self.auth_rule.name,
                                reason="Too many authentication attempts",
                                banned=just_banned,
                            ),
                            None,
                        )
                auth_key_to_sync = auth_key

            # Soft campus-NAT IP burst cap for unauthenticated / auth traffic (never locks out JWT users)
            if self.nat_ip_rule is not None and norm_path.startswith("/api/") and not is_user_subject:
                nat_ok, nat_retry = self._consume_rule(f"nat:{clean_ip}", self.nat_ip_rule, ts)
                if not nat_ok:
                    return (
                        ShieldDecision(
                            allowed=False,
                            status_code=429,
                            retry_after=nat_retry,
                            rule=self.nat_ip_rule.name,
                            reason="Too many requests from this network; please retry shortly.",
                            banned=False,
                        ),
                        None,
                    )

            # General API tier (for non-strict-auth API routes): verified JWT users get isolated `user:<sub_id>` buckets
            elif norm_path.startswith("/api/"):
                gen_key = f"gen:{clean_subj}" if is_user_subject else f"gen:{clean_ip}"
                gen_ok, gen_retry = self._consume_rule(gen_key, self.general_rule, ts)
                if not gen_ok:
                    just_banned = self._record_429_strike(clean_ip, ts) if self.enable_ip_ban else False
                    return (
                        ShieldDecision(
                            allowed=False,
                            status_code=429,
                            retry_after=int(math.ceil(self.ban_ttl_seconds)) if just_banned else gen_retry,
                            rule=self.general_rule.name,
                            reason="Too many API requests",
                            banned=just_banned,
                        ),
                        None,
                    )

            # Global burst shield protects DB/runtime from distributed flood overload
            global_ok, global_retry = self._consume_rule("global:__all__", self.global_rule, ts)
            if not global_ok:
                return (
                    ShieldDecision(
                        allowed=False,
                        status_code=429,
                        retry_after=global_retry,
                        rule=self.global_rule.name,
                        reason="Global burst shield triggered",
                        banned=False,
                    ),
                    None,
                )

        return ShieldDecision(allowed=True), auth_key_to_sync

    def record_shared_auth_rejection(
        self,
        ip: str,
        retry_after: int,
        now: Optional[float] = None,
    ) -> ShieldDecision:
        """Record a Redis-backed strict-auth rejection (and strike only when IP ban is enabled)."""
        ts = time.monotonic() if now is None else float(now)
        clean_ip = (ip or "unknown").strip() or "unknown"
        just_banned = False
        if self.enable_ip_ban:
            with self._lock:
                just_banned = self._record_429_strike(clean_ip, ts)
        return ShieldDecision(
            allowed=False,
            status_code=429,
            retry_after=int(math.ceil(self.ban_ttl_seconds)) if just_banned else max(1, int(retry_after)),
            rule=self.auth_rule.name,
            reason="Too many authentication attempts",
            banned=just_banned,
        )

    def check_request(
        self,
        ip: str,
        path: str,
        method: str = "GET",
        subject_key: Optional[str] = None,
        now: Optional[float] = None,
    ) -> ShieldDecision:
        """Evaluate global burst, optional IP ban-list, auth strict, NAT burst, and general API rules."""
        decision, auth_key = self.check_request_local(
            ip=ip,
            path=path,
            method=method,
            subject_key=subject_key,
            now=now,
        )
        if not decision.allowed:
            return decision
        if auth_key is not None:
            shared = self._check_shared_auth_limit(auth_key)
            if shared is not None and not shared[0]:
                return self.record_shared_auth_rejection(ip, shared[1], now=now)
        return decision

    def check_target_cooldown(
        self,
        target_key: str,
        cooldown_seconds: float = 60.0,
        consume: bool = True,
        now: Optional[float] = None,
    ) -> ShieldDecision:
        """Enforce bounded per-target cooldown (e.g., 1 OTP/60s per email/account)."""
        if not self.enabled or cooldown_seconds <= 0:
            return ShieldDecision(allowed=True, rule="target_cooldown")

        clean_target = (target_key or "").strip().lower()
        if not clean_target:
            return ShieldDecision(allowed=True, rule="target_cooldown")

        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            next_allowed = self._target_cooldowns.get(clean_target)
            if next_allowed is not None and ts < next_allowed:
                self._target_cooldowns.move_to_end(clean_target)
                retry_after = max(1, int(math.ceil(next_allowed - ts)))
                return ShieldDecision(
                    allowed=False,
                    status_code=429,
                    retry_after=retry_after,
                    rule="target_cooldown",
                    reason="Cooldown active for target",
                )
            if consume:
                self._lru_put(
                    self._target_cooldowns,
                    clean_target,
                    ts + float(cooldown_seconds),
                    self.max_target_keys,
                )
        return ShieldDecision(allowed=True, rule="target_cooldown")

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._windows.clear()
            self._strikes.clear()
            self._banned_ips.clear()
            self._target_cooldowns.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "buckets": len(self._buckets),
                "windows": len(self._windows),
                "strikes": len(self._strikes),
                "banned_ips": len(self._banned_ips),
                "target_cooldowns": len(self._target_cooldowns),
                "max_keys": self.max_keys,
                "max_target_keys": self.max_target_keys,
            }
