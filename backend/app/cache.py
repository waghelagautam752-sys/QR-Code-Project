"""Bounded LRU+TTL L1 cache + Redis L2 with orjson, MGET, INCR pipeline, SingleFlight, and SWR."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import threading
import time
from typing import Any, Callable, Optional, Sequence, TypeVar

from .engine.fast_json import dumps_str as _fast_dumps_str, loads as _fast_loads
from .engine.timing import record_cache_status, record_phase_ms

logger = logging.getLogger("envision.cache")
T = TypeVar("T")


def _is_vercel_runtime() -> bool:
    raw = os.getenv("VERCEL", "").strip().lower()
    return raw in {"1", "true", "yes", "on"} or bool(os.getenv("VERCEL_ENV", "").strip())


COMPETITION_CACHE_KEYS = (
    "envision:admin:college_leaderboard",
    "envision:admin:college_scores",
    "envision:admin:event_stats",
    "envision:admin:volunteer_scan_counts",
    "envision:admin:winner",
    "envision:admin:dashboard",
    "envision:live:graph_snapshot",
)

PUBLIC_COLLEGES_CACHE_KEY = "envision:public:colleges"
AUDIT_MODE_CACHE_KEY = "envision:sys:audit_mode"


def _log_cache_event(level: int, event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    logger.log(level, _fast_dumps_str(payload))


class _Flight:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: Optional[BaseException] = None


class _LocalSingleFlight:
    """Zero-dependency single-flight coalescer for cache stampede protection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, _Flight] = {}

    def do(self, key: str, fn: Callable[[], T]) -> T:
        with self._lock:
            existing = self._inflight.get(key)
            if existing is None:
                flight = _Flight()
                self._inflight[key] = flight
                is_leader = True
            else:
                flight = existing
                is_leader = False

        if not is_leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value  # type: ignore[return-value]

        try:
            result = fn()
            flight.value = result
            return result
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is flight:
                    del self._inflight[key]
            flight.event.set()


class BoundedTTLCache:
    """Thread-safe O(1) LRU + TTL bounded cache backed by OrderedDict with optional SWR window."""

    def __init__(self, max_entries: int = 10000, default_ttl: float = 60.0) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if default_ttl < 0:
            raise ValueError("default_ttl must be >= 0")
        self.max_entries = int(max_entries)
        self.default_ttl = float(default_ttl)
        self._lock = threading.RLock()
        self._store: OrderedDict[str, tuple[Any, float, float]] = OrderedDict()

    def get(self, key: str, default: Any = None) -> Any:
        val, _ = self.get_with_freshness(key, default=default)
        return val

    def get_with_freshness(self, key: str, default: Any = None) -> tuple[Any, bool]:
        """Return `(value, is_stale)`; expired past `hard_expires_at` returns `(default, False)`."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return default, False
            value, soft_exp, hard_exp = entry
            if now >= hard_exp:
                self._store.pop(key, None)
                return default, False
            self._store.move_to_end(key)
            return value, (now >= soft_exp)

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[float] = None,
        *,
        swr_seconds: float = 0.0,
    ) -> None:
        ttl = self.default_ttl if ttl_seconds is None else float(ttl_seconds)
        with self._lock:
            if ttl <= 0:
                self._store.pop(key, None)
                return
            now = time.monotonic()
            soft_exp = now + ttl
            hard_exp = soft_exp + max(0.0, float(swr_seconds))
            if key in self._store:
                self._store[key] = (value, soft_exp, hard_exp)
                self._store.move_to_end(key)
                return
            while len(self._store) >= self.max_entries:
                self._store.popitem(last=False)
            self._store[key] = (value, soft_exp, hard_exp)

    def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        removed = 0
        with self._lock:
            for key in keys:
                if self._store.pop(key, None) is not None:
                    removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def purge_expired(self) -> int:
        now = time.monotonic()
        removed = 0
        with self._lock:
            expired_keys = [k for k, (_, _, hard_exp) in self._store.items() if now >= hard_exp]
            for key in expired_keys:
                self._store.pop(key, None)
                removed += 1
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def __contains__(self, key: str) -> bool:
        sentinel = object()
        return self.get(key, sentinel) is not sentinel


class CacheService:
    """Two-tier cache (L1 BoundedTTLCache + L2 Redis) with orjson, MGET, SingleFlight, and SWR."""

    def __init__(
        self,
        redis_url: str = "",
        default_ttl: int = 60,
        max_entries: int = 10000,
        backoff_base_seconds: float = 5.0,
        backoff_max_seconds: float = 60.0,
    ) -> None:
        self.redis_url = (redis_url or "").strip()
        self.default_ttl = max(1, int(default_ttl))
        self.backoff_base_seconds = max(0.5, float(backoff_base_seconds))
        self.backoff_max_seconds = max(self.backoff_base_seconds, float(backoff_max_seconds))

        self._lock = threading.RLock()
        self._local = BoundedTTLCache(max_entries=max_entries, default_ttl=float(self.default_ttl))
        self._local_counters: dict[str, tuple[int, float]] = {}
        self._single_flight = _LocalSingleFlight()
        self._swr_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="envision-swr")
        self._swr_inflight: set[str] = set()
        self._stats = {"l1_hits": 0, "swr_hits": 0, "redis_hits": 0, "misses": 0}
        self._redis_client: Any = None
        self._circuit_open_until: float = 0.0
        self._consecutive_failures: int = 0

        if self.redis_url:
            self._try_connect_redis(ping=not _is_vercel_runtime())

    def _inc_stat(self, name: str) -> None:
        with self._lock:
            self._stats[name] = self._stats.get(name, 0) + 1

    def _trip_circuit(self, operation: str, exc: Exception) -> None:
        with self._lock:
            old_client = self._redis_client
            self._redis_client = None
            self._consecutive_failures += 1
            exponent = min(self._consecutive_failures - 1, 10)
            delay = min(self.backoff_max_seconds, self.backoff_base_seconds * (2**exponent))
            self._circuit_open_until = time.monotonic() + delay
            failures = self._consecutive_failures
        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                pass
            try:
                pool = getattr(old_client, "connection_pool", None)
                if pool is not None:
                    pool.disconnect()
            except Exception:
                pass
        _log_cache_event(
            logging.WARNING,
            "cache_redis_circuit_open",
            operation=operation,
            failures=failures,
            backoff_seconds=round(delay, 2),
            error_type=type(exc).__name__,
            error=str(exc),
        )

    def _try_connect_redis(self, *, ping: bool = True) -> Any:
        if not self.redis_url:
            return None
        with self._lock:
            now = time.monotonic()
            if self._redis_client is not None:
                return self._redis_client
            if now < self._circuit_open_until:
                return None

        t0 = time.perf_counter()
        try:
            import redis  # type: ignore

            max_conns = max(1, int(os.getenv("REDIS_MAX_CONNECTIONS", "20")))
            client = redis.Redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                retry_on_timeout=False,
                health_check_interval=30,
                max_connections=max_conns,
            )
            if ping:
                client.ping()
        except Exception as exc:
            record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
            self._trip_circuit("connect", exc)
            return None

        if ping:
            record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)

        with self._lock:
            was_recovering = self._consecutive_failures > 0
            self._redis_client = client
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
        if was_recovering:
            _log_cache_event(logging.INFO, "cache_redis_recovered")
        return client

    def _get_redis_client(self) -> Any:
        if not self.redis_url:
            return None
        with self._lock:
            if self._redis_client is not None:
                return self._redis_client
            if time.monotonic() < self._circuit_open_until:
                return None
        return self._try_connect_redis()

    @property
    def is_redis_active(self) -> bool:
        with self._lock:
            return self._redis_client is not None

    def _decode_json(self, key: str, raw: Any) -> Optional[Any]:
        try:
            return _fast_loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except (TypeError, ValueError):
            self._local.delete(key)
            return None

    def mget_raw(self, keys: Sequence[str]) -> list[Optional[str]]:
        """Fetch multiple raw string values in a single Redis MGET round trip."""
        if not keys:
            return []
        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                values = client.mget(list(keys))
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                out: list[Optional[str]] = []
                for v in values:
                    if v is None:
                        out.append(None)
                    elif isinstance(v, (bytes, bytearray)):
                        out.append(v.decode("utf-8"))
                    else:
                        out.append(v if isinstance(v, str) else str(v))
                return out
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("mget", exc)

        local_out: list[Optional[str]] = []
        for k in keys:
            raw = self._local.get(k)
            local_out.append(None if raw is None else (raw if isinstance(raw, str) else str(raw)))
        return local_out

    def incr_with_ttl(self, key: str, ttl_seconds: int) -> int:
        """Atomically increment integer counter and set expiry in 1 pipelined Redis round trip."""
        ttl = max(1, int(ttl_seconds))
        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                pipe = client.pipeline(transaction=False)
                pipe.incr(key)
                pipe.expire(key, ttl)
                res = pipe.execute()
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                return int(res[0])
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("incr_pipe", exc)

        now = time.monotonic()
        with self._lock:
            entry = self._local_counters.get(key)
            if entry is None or now >= entry[1]:
                val = 1
                self._local_counters[key] = (val, now + ttl)
                if len(self._local_counters) > 20000:
                    expired = [k for k, (_, exp) in self._local_counters.items() if now >= exp]
                    for k in expired[:1000]:
                        self._local_counters.pop(k, None)
                return val
            val = entry[0] + 1
            self._local_counters[key] = (val, entry[1])
            return val

    def get_json(
        self,
        key: str,
        *,
        l1_ttl_seconds: float = 0.0,
        swr_seconds: float = 0.0,
    ) -> Optional[Any]:
        if l1_ttl_seconds > 0:
            raw_l1, is_stale = self._local.get_with_freshness(key)
            if raw_l1 is not None:
                decoded = self._decode_json(key, raw_l1)
                if decoded is not None:
                    self._inc_stat("swr_hits" if is_stale else "l1_hits")
                    record_cache_status("SWR" if is_stale else "L1")
                    if is_stale and swr_seconds > 0:
                        self._schedule_l1_refresh_from_redis(key, l1_ttl_seconds, swr_seconds)
                    return decoded

        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                raw = client.get(key)
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                if raw is not None:
                    if l1_ttl_seconds > 0:
                        self._local.set(key, raw, ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
                    self._inc_stat("redis_hits")
                    record_cache_status("REDIS")
                    return self._decode_json(key, raw)
                self._inc_stat("misses")
                record_cache_status("MISS")
                return None
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("get", exc)

        raw_local = self._local.get(key)
        if raw_local is None:
            self._inc_stat("misses")
            record_cache_status("MISS")
            return None
        self._inc_stat("l1_hits")
        record_cache_status("L1")
        return self._decode_json(key, raw_local)

    def set_json(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
        *,
        l1_ttl_seconds: float = 0.0,
        swr_seconds: float = 0.0,
    ) -> None:
        ttl = self.default_ttl if ttl_seconds is None else int(ttl_seconds)
        payload = _fast_dumps_str(value)

        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                if ttl <= 0:
                    client.delete(key)
                    self._local.delete(key)
                else:
                    client.setex(key, ttl, payload)
                    if l1_ttl_seconds > 0:
                        self._local.set(key, payload, ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                return
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("set", exc)

        self._local.set(key, payload, ttl_seconds=float(ttl), swr_seconds=swr_seconds)

    def get_str(
        self,
        key: str,
        *,
        l1_ttl_seconds: float = 0.0,
        swr_seconds: float = 0.0,
    ) -> Optional[str]:
        if l1_ttl_seconds > 0:
            raw_l1, is_stale = self._local.get_with_freshness(key)
            if raw_l1 is not None:
                val = raw_l1 if isinstance(raw_l1, str) else str(raw_l1)
                self._inc_stat("swr_hits" if is_stale else "l1_hits")
                record_cache_status("SWR" if is_stale else "L1")
                if is_stale and swr_seconds > 0:
                    self._schedule_l1_refresh_from_redis(key, l1_ttl_seconds, swr_seconds)
                return val

        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                raw = client.get(key)
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                if raw is None:
                    self._inc_stat("misses")
                    record_cache_status("MISS")
                    return None
                decoded = (
                    raw.decode("utf-8")
                    if isinstance(raw, (bytes, bytearray))
                    else (raw if isinstance(raw, str) else str(raw))
                )
                if l1_ttl_seconds > 0:
                    self._local.set(key, decoded, ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
                self._inc_stat("redis_hits")
                record_cache_status("REDIS")
                return decoded
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("get", exc)

        raw_local = self._local.get(key)
        if raw_local is None:
            self._inc_stat("misses")
            record_cache_status("MISS")
            return None
        self._inc_stat("l1_hits")
        record_cache_status("L1")
        return raw_local if isinstance(raw_local, str) else str(raw_local)

    def set_str(
        self,
        key: str,
        value: str,
        ttl_seconds: Optional[int] = None,
        *,
        l1_ttl_seconds: float = 0.0,
        swr_seconds: float = 0.0,
    ) -> None:
        ttl = self.default_ttl if ttl_seconds is None else int(ttl_seconds)
        payload = value if isinstance(value, str) else str(value)

        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                if ttl <= 0:
                    client.delete(key)
                    self._local.delete(key)
                else:
                    client.setex(key, ttl, payload)
                    if l1_ttl_seconds > 0:
                        self._local.set(key, payload, ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                return
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("set", exc)

        self._local.set(key, payload, ttl_seconds=float(ttl), swr_seconds=swr_seconds)

    def get_or_load_str(
        self,
        key: str,
        loader: Callable[[], str],
        *,
        ttl_seconds: Optional[int] = None,
        l1_ttl_seconds: float = 15.0,
        swr_seconds: float = 30.0,
    ) -> str:
        """Single-flight + SWR cached string loader (eliminates cache stampedes)."""
        cached = self.get_str(key, l1_ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
        if cached is not None:
            return cached

        def _fill() -> str:
            recheck = self.get_str(key, l1_ttl_seconds=l1_ttl_seconds)
            if recheck is not None:
                return recheck
            fresh = loader()
            self.set_str(
                key,
                fresh,
                ttl_seconds=ttl_seconds,
                l1_ttl_seconds=l1_ttl_seconds,
                swr_seconds=swr_seconds,
            )
            return fresh

        return self._single_flight.do(key, _fill)

    def _schedule_l1_refresh_from_redis(
        self, key: str, l1_ttl_seconds: float, swr_seconds: float
    ) -> None:
        with self._lock:
            if key in self._swr_inflight:
                return
            self._swr_inflight.add(key)

        def _refresh() -> None:
            try:
                client = self._get_redis_client()
                if client is None:
                    return
                raw = client.get(key)
                if raw is not None:
                    decoded = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
                    self._local.set(key, decoded, ttl_seconds=l1_ttl_seconds, swr_seconds=swr_seconds)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._swr_inflight.discard(key)

        try:
            self._swr_executor.submit(_refresh)
        except RuntimeError:
            with self._lock:
                self._swr_inflight.discard(key)

    def delete(self, *keys: str) -> None:
        if not keys:
            return
        client = self._get_redis_client()
        if client is not None:
            t0 = time.perf_counter()
            try:
                client.delete(*keys)
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
            except Exception as exc:
                record_phase_ms("redis", (time.perf_counter() - t0) * 1000.0)
                self._trip_circuit("delete", exc)
        self._local.delete(*keys)

    def invalidate_competition_caches(self) -> None:
        """Invalidate all cached admin competition and live-graph aggregates."""
        self.delete(*COMPETITION_CACHE_KEYS)

    def invalidate_catalog_caches(self) -> None:
        """Invalidate cached public catalog payloads (approved colleges and CC codes)."""
        self.delete(PUBLIC_COLLEGES_CACHE_KEY)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            circuit_open = self._redis_client is None and bool(self.redis_url) and now < self._circuit_open_until
            return {
                "backend": "redis" if self._redis_client is not None else "memory",
                "redis_configured": bool(self.redis_url),
                "redis_active": self._redis_client is not None,
                "circuit_open": circuit_open,
                "consecutive_failures": self._consecutive_failures,
                "local_entries": len(self._local),
                "local_max_entries": self._local.max_entries,
                **dict(self._stats),
            }

    def close(self) -> None:
        """Shut down SWR background executor cleanly."""
        try:
            self._swr_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
