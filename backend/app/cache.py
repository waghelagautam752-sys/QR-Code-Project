"""Redis cache and shared rate limiter with thread-safe in-memory fallback."""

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
    """Caches admin college leaderboards/stats and enforces rate limits."""

    def __init__(self, redis_url: str, default_ttl: int = 60) -> None:
        self.redis_url = redis_url
        self.default_ttl = default_ttl
        self._redis_client: Any = None
        self._lock = threading.RLock()
        self._memory_store: dict[str, tuple[str, float]] = {}
        self._rate_counters: dict[str, tuple[int, float]] = {}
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

    def check_rate_limit(self, identifier: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        """Fixed-window rate limiter backed by Redis (or in-memory fallback)."""
        bucket = f"envision:rl:{identifier}"
        if self._redis_client is not None:
            try:
                pipe = self._redis_client.pipeline()
                pipe.incr(bucket)
                pipe.ttl(bucket)
                count, ttl = pipe.execute()
                if ttl == -1:
                    self._redis_client.expire(bucket, window_seconds)
                remaining = max(0, limit - int(count))
                return int(count) <= limit, remaining
            except Exception:
                pass

        now = time.monotonic()
        with self._lock:
            entry = self._rate_counters.get(bucket)
            if entry is None or now >= entry[1]:
                self._rate_counters[bucket] = (1, now + window_seconds)
                return True, max(0, limit - 1)
            count, reset_at = entry
            new_count = count + 1
            self._rate_counters[bucket] = (new_count, reset_at)
            remaining = max(0, limit - new_count)
            return new_count <= limit, remaining
