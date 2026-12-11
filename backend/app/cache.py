"""Redis cache with a thread-safe in-memory fallback."""

import json
import threading
import time
from typing import Any, Optional


COMPETITION_CACHE_KEYS = (
    "envision:admin:college_leaderboard",
    "envision:admin:college_scores",
    "envision:admin:event_stats",
    "envision:admin:winner",
    "envision:admin:dashboard",
)


class CacheService:
    """Caches admin college leaderboards/stats with a Redis or in-memory backend."""

    def __init__(self, redis_url: str, default_ttl: int = 60) -> None:
        self.redis_url = redis_url
        self.default_ttl = default_ttl
        self._redis_client: Any = None
        self._lock = threading.RLock()
        self._memory_store: dict[str, tuple[str, float]] = {}
        self._init_redis()

    def _init_redis(self) -> None:
        if not self.redis_url:
            return
        try:
            import redis  # type: ignore

            client = redis.Redis.from_url(self.redis_url, decode_responses=True, socket_connect_timeout=1.5)
            client.ping()
            self._redis_client = client
        except Exception:
            self._redis_client = None

    @property
    def is_redis_active(self) -> bool:
        return self._redis_client is not None

    def get_json(self, key: str) -> Optional[Any]:
        if self._redis_client is not None:
            try:
                raw = self._redis_client.get(key)
                return json.loads(raw) if raw is not None else None
            except Exception:
                pass
        with self._lock:
            item = self._memory_store.get(key)
            if item is None:
                return None
            raw, expires_at = item
            if time.monotonic() > expires_at:
                self._memory_store.pop(key, None)
                return None
            return json.loads(raw)

    def set_json(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl
        payload = json.dumps(value)
        if self._redis_client is not None:
            try:
                self._redis_client.setex(key, ttl, payload)
                return
            except Exception:
                pass
        with self._lock:
            self._memory_store[key] = (payload, time.monotonic() + ttl)

    def delete(self, *keys: str) -> None:
        if not keys:
            return
        if self._redis_client is not None:
            try:
                self._redis_client.delete(*keys)
            except Exception:
                pass
        with self._lock:
            for k in keys:
                self._memory_store.pop(k, None)

    def invalidate_competition_caches(self) -> None:
        """Invalidate all cached admin competition aggregates after score changes."""
        self.delete(*COMPETITION_CACHE_KEYS)
