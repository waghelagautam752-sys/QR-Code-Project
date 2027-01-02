"""Comprehensive tests for the custom backend performance engine (Thread 4)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Any, Optional
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient
import pytest

from backend.app.cache import AUDIT_MODE_CACHE_KEY, PUBLIC_COLLEGES_CACHE_KEY, CacheService
from backend.app.config import Settings
from backend.app.db import Database
from backend.app.engine import (
    ENGINE_METRICS,
    HAS_ORJSON,
    EngineMetrics,
    HttpPerformanceEngineMiddleware,
    compute_weak_etag,
    dumps_bytes,
    dumps_str,
    loads,
)
from backend.app.engine.http_engine import STATIC_CACHE_CONTROL
from backend.app.engine.session_store import (
    REVOKED_KEY_PREFIX,
    SESSION_KEY_PREFIX,
    SESSION_STORE,
    USER_EPOCH_KEY_PREFIX,
    DistributedSessionStore,
)
from backend.app.engine.telemetry_engine import (
    SingleFlightGroup,
    _bucket_velocity_python,
    _query_velocity_points,
    matches_if_none_match,
)
from backend.app.main import create_app
from backend.app.schemas import VelocityPoint
from backend.app.security import (
    authenticate_bearer_token,
    clear_session_caches,
    create_access_token,
    create_session,
    get_audit_mode_state,
    hash_password,
    invalidate_session_cache,
    invalidate_user_auth_cache,
)
from backend.app.services.qr_service import resolve_and_verify_qr
from backend.app.services.volunteer_service import verify_volunteer_game_assignment


class _FakeRedisCache:
    """Minimal Redis-compatible CacheService double with call tracking and failure injection."""

    def __init__(self) -> None:
        self.is_redis_active = True
        self.store: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}
        self.get_calls: list[str] = []
        self.set_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.fail_next = False

    def _maybe_fail(self) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated redis outage")

    def get_json(self, key: str) -> Any:
        self.get_calls.append(key)
        self._maybe_fail()
        return self.store.get(key)

    def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.set_calls.append(key)
        self._maybe_fail()
        self.store[key] = value
        self.ttls[key] = ttl_seconds

    def get_str(self, key: str) -> Optional[str]:
        self.get_calls.append(key)
        self._maybe_fail()
        val = self.store.get(key)
        return val if isinstance(val, str) else None

    def set_str(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        self.set_calls.append(key)
        self._maybe_fail()
        self.store[key] = value
        self.ttls[key] = ttl_seconds

    def delete(self, *keys: str) -> None:
        self._maybe_fail()
        for key in keys:
            self.delete_calls.append(key)
            self.store.pop(key, None)

    def invalidate_catalog_caches(self) -> None:
        self.delete(PUBLIC_COLLEGES_CACHE_KEY)


def _login(client: TestClient, email: str, password: str = "Envision@2026") -> str:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 1. fast_json & metrics
# ---------------------------------------------------------------------------
def test_fast_json_roundtrip_default_str_and_weak_etag() -> None:
    assert isinstance(HAS_ORJSON, bool)
    ts = datetime(2026, 12, 27, 15, 30, 0, tzinfo=timezone.utc)
    payload = {
        "event": "envision-2026",
        "scores": [10, 5, 15],
        "unicode": "arena-\u26a1",
        "ts": ts,
    }
    raw = dumps_bytes(payload)
    assert isinstance(raw, bytes)
    assert b"\n" not in raw
    as_str = dumps_str(payload)
    assert isinstance(as_str, str)
    assert as_str.encode("utf-8") == raw

    decoded_bytes = loads(raw)
    decoded_ba = loads(bytearray(raw))
    decoded_str = loads(as_str)
    expected = {
        "event": "envision-2026",
        "scores": [10, 5, 15],
        "unicode": "arena-\u26a1",
        "ts": str(ts) if not HAS_ORJSON else "2026-12-27T15:30:00+00:00",
    }
    assert decoded_bytes == expected
    assert decoded_ba == expected
    assert decoded_str == expected

    etag = compute_weak_etag(raw)
    assert etag == f'W/"{hashlib.sha256(raw).hexdigest()[:16]}"'
    assert compute_weak_etag(raw + b" ") != etag


def test_engine_metrics_counters_timings_and_reset() -> None:
    m = EngineMetrics()
    m.inc("req", 2)
    m.inc("req", 3)
    for sample in [1.0, 2.0, 3.0, 4.0, 20.0]:
        m.observe_ms("dur", sample)
    snap = m.snapshot()
    assert snap["counters"] == {"req": 5}
    dur = snap["timings"]["dur"]
    assert dur["count"] == 5
    assert dur["min_ms"] == 1.0
    assert dur["max_ms"] == 20.0
    assert dur["last_ms"] == 20.0
    assert dur["p95_ms"] == 20.0
    m.reset()
    empty = m.snapshot()
    assert empty["counters"] == {}
    assert empty["timings"] == {}
    assert empty["routes"] == {}
    assert empty["slow_requests_count"] == 0


# ---------------------------------------------------------------------------
# 2. HttpPerformanceEngineMiddleware
# ---------------------------------------------------------------------------
def test_http_engine_middleware_gzip_cache_control_server_timing_and_sse() -> None:
    ENGINE_METRICS.reset()
    app = FastAPI()

    large_data = {"items": [{"id": i, "label": f"college-entry-{i:04d}"} for i in range(80)]}
    large_asset = "/* env2026 */\n" + ("body { color: #CCFF00; }\n" * 100)

    @app.get("/api/health")
    async def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/api/large")
    async def large_api() -> JSONResponse:
        return JSONResponse(large_data)

    @app.get("/api/sse")
    async def sse() -> StreamingResponse:
        async def _gen():
            yield b"event: ping\ndata: first\n\n"
            yield b"event: ping\ndata: " + (b"x" * 1500) + b"\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @app.get("/api/err")
    async def err() -> JSONResponse:
        return JSONResponse({"error": "x" * 1500}, status_code=500)

    @app.get("/api/preencoded")
    async def preencoded() -> PlainTextResponse:
        raw = gzip.compress(b"z" * 2048)
        resp = PlainTextResponse("ignored", media_type="application/json")
        resp.body = raw
        resp.headers["content-encoding"] = "gzip"
        resp.headers["content-length"] = str(len(raw))
        return resp

    @app.get("/page")
    async def page() -> PlainTextResponse:
        return PlainTextResponse("<html>" + ("hello " * 300) + "</html>", media_type="text/html")

    @app.get("/static/css/app.css")
    async def static_css() -> PlainTextResponse:
        return PlainTextResponse(large_asset, media_type="text/css")

    @app.get("/static/css/custom.css")
    async def static_custom() -> PlainTextResponse:
        return PlainTextResponse(
            large_asset,
            media_type="text/css",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    wrapped = HttpPerformanceEngineMiddleware(app)
    client = TestClient(wrapped)

    try:
        # 1. Tiny /api/health: NOT gzipped, HAS Server-Timing, NO Cache-Control added by middleware
        r_health = client.get("/api/health", headers={"Accept-Encoding": "gzip"})
        assert r_health.status_code == 200
        assert "content-encoding" not in r_health.headers
        assert "server-timing" in r_health.headers
        assert r_health.headers["server-timing"].startswith("app;dur=")
        assert "cache-control" not in r_health.headers
        assert "accept-encoding" in r_health.headers.get("vary", "").lower()

        # 2. Large /api/large (>= 1024B): compressed, valid gunzip, accurate content-length, no Cache-Control
        r_large = client.get("/api/large", headers={"Accept-Encoding": "gzip"})
        assert r_large.status_code == 200
        assert r_large.headers.get("content-encoding") == "gzip"
        assert "accept-encoding" in r_large.headers.get("vary", "").lower()
        assert "server-timing" in r_large.headers
        assert "cache-control" not in r_large.headers
        assert r_large.json() == large_data

        # 3. Verify raw gzip wire bytes and content-length directly via ASGI
        async def _raw_get(path: str, req_headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, str], bytes]:
            sent: list[dict[str, Any]] = []
            req_done = False

            async def _receive() -> dict[str, Any]:
                nonlocal req_done
                if not req_done:
                    req_done = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                return {"type": "http.disconnect"}

            async def _send(msg: dict[str, Any]) -> None:
                sent.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("latin-1"),
                "query_string": b"",
                "headers": req_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            }
            await wrapped(scope, _receive, _send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
            return int(start["status"]), hdrs, body

        st, hdrs, wire_body = asyncio.run(_raw_get("/api/large", [(b"accept-encoding", b"gzip")]))
        assert st == 200
        assert hdrs["content-encoding"] == "gzip"
        assert int(hdrs["content-length"]) == len(wire_body)
        assert json.loads(gzip.decompress(wire_body).decode("utf-8")) == large_data

        # 4. gzip;q=0 and non-200 and pre-encoded skip compression
        st_q0, hdrs_q0, _ = asyncio.run(_raw_get("/api/large", [(b"accept-encoding", b"gzip;q=0")]))
        assert st_q0 == 200 and "content-encoding" not in hdrs_q0
        st_err, hdrs_err, _ = asyncio.run(_raw_get("/api/err", [(b"accept-encoding", b"gzip")]))
        assert st_err == 500 and "content-encoding" not in hdrs_err
        st_pre, hdrs_pre, _ = asyncio.run(_raw_get("/api/preencoded", [(b"accept-encoding", b"gzip")]))
        assert st_pre == 200 and hdrs_pre["content-encoding"] == "gzip"

        # 5. HTML /page: NEVER sets Cache-Control or Server-Timing
        r_page = client.get("/page", headers={"Accept-Encoding": "gzip"})
        assert r_page.status_code == 200
        assert "cache-control" not in r_page.headers
        assert "server-timing" not in r_page.headers
        assert r_page.headers.get("content-encoding") == "gzip"

        # 6. /static/*: sets Cache-Control ONLY when unset, omits Server-Timing
        r_static = client.get("/static/css/app.css", headers={"Accept-Encoding": "gzip"})
        assert r_static.status_code == 200
        assert r_static.headers["cache-control"] == STATIC_CACHE_CONTROL.decode("ascii")
        assert "server-timing" not in r_static.headers
        assert r_static.headers.get("content-encoding") == "gzip"

        r_custom = client.get("/static/css/custom.css", headers={"Accept-Encoding": "gzip"})
        assert r_custom.headers["cache-control"] == "public, max-age=3600"

        # 7. SSE text/event-stream: streams incrementally without buffering or gzip
        async def _verify_sse_unbuffered() -> None:
            gate = asyncio.Event()
            first_chunk_seen = asyncio.Event()
            chunks_seen: list[bytes] = []
            sse_headers: dict[str, str] = {}

            async def _inner_sse(scope: Any, receive: Any, send: Any) -> None:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
                    }
                )
                await send({"type": "http.response.body", "body": b"data: one\n\n", "more_body": True})
                await gate.wait()
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"data: " + (b"y" * 2048) + b"\n\n",
                        "more_body": False,
                    }
                )

            sse_mw = HttpPerformanceEngineMiddleware(_inner_sse)
            req_done = False

            async def _receive() -> dict[str, Any]:
                nonlocal req_done
                if not req_done:
                    req_done = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                return {"type": "http.disconnect"}

            async def _send(msg: dict[str, Any]) -> None:
                if msg["type"] == "http.response.start":
                    for k, v in msg["headers"]:
                        sse_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
                elif msg["type"] == "http.response.body":
                    chunks_seen.append(msg.get("body", b""))
                    first_chunk_seen.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/live/graph-stream",
                "raw_path": b"/api/live/graph-stream",
                "query_string": b"",
                "headers": [(b"accept-encoding", b"gzip")],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            }
            task = asyncio.create_task(sse_mw(scope, _receive, _send))
            await asyncio.wait_for(first_chunk_seen.wait(), timeout=2.0)
            assert chunks_seen == [b"data: one\n\n"]
            assert "content-encoding" not in sse_headers
            assert "cache-control" not in sse_headers
            assert "server-timing" in sse_headers
            gate.set()
            await asyncio.wait_for(task, timeout=2.0)
            assert len(chunks_seen) == 2

        asyncio.run(_verify_sse_unbuffered())

        # 8. Metrics recorded compressed responses and API counts
        snap = ENGINE_METRICS.snapshot()
        assert snap["counters"]["http.api.requests"] >= 5
        assert snap["counters"]["http.gzip.compressed"] >= 4
        assert snap["counters"]["http.gzip.bytes_saved"] > 0
    finally:
        ENGINE_METRICS.reset()


def test_full_app_health_preserves_cache_control_and_reports_engine_status(
    test_settings: Settings,
) -> None:
    app = create_app(settings=test_settings, seed_on_startup=False, enable_rate_limit=False)
    try:
        with TestClient(app) as client:
            resp = client.get("/api/health", headers={"Accept-Encoding": "gzip"})
            assert resp.status_code == 200
            assert resp.headers["cache-control"] == "no-store"
            assert "server-timing" in resp.headers
            body = resp.json()
            for key in (
                "status",
                "database",
                "storage",
                "cache",
                "audit_mode",
                "project",
                "database_active",
                "redis_active",
                "serverless_polling",
                "engine",
            ):
                assert key in body
            expected_backend = "orjson" if HAS_ORJSON else "stdlib"
            assert body["engine"]["json_backend"] == expected_backend
            assert isinstance(body["engine"]["metrics"], dict)

            static_resp = client.get("/static/css/styles.css", headers={"Accept-Encoding": "gzip"})
            assert static_resp.status_code == 200
            assert static_resp.headers["cache-control"] == STATIC_CACHE_CONTROL.decode("ascii")
    finally:
        db = getattr(app.state, "db", None)
        if db is not None:
            db.close()


# ---------------------------------------------------------------------------
# 3. SingleFlightGroup
# ---------------------------------------------------------------------------
def test_single_flight_coalesces_concurrent_calls_and_cleans_up_on_exception() -> None:
    group = SingleFlightGroup()
    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def _work() -> str:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=2.0)
        return "shared-value"

    def _run_caller(_: int) -> str:
        return group.do("snap", _work)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_run_caller, i) for i in range(8)]
        assert entered.wait(timeout=2.0)
        time.sleep(0.05)
        release.set()
        results = [f.result(timeout=2.0) for f in futures]

    assert calls == 1
    assert results == ["shared-value"] * 8

    # Exception propagation + cleanup (no leaked inflight key!)
    err_entered = threading.Event()
    err_release = threading.Event()
    err_calls = 0

    def _fail() -> str:
        nonlocal err_calls
        with calls_lock:
            err_calls += 1
        err_entered.set()
        err_release.wait(timeout=2.0)
        raise RuntimeError("boom-single-flight")

    with ThreadPoolExecutor(max_workers=4) as pool:
        err_futures = [pool.submit(group.do, "fail-key", _fail) for _ in range(4)]
        assert err_entered.wait(timeout=2.0)
        time.sleep(0.05)
        err_release.set()
        errors = []
        for f in err_futures:
            with pytest.raises(RuntimeError, match="boom-single-flight"):
                f.result(timeout=2.0)
            errors.append(True)

    assert err_calls == 1
    assert len(errors) == 4
    assert "fail-key" not in group._inflight

    # Subsequent call on the same key runs cleanly and succeeds
    assert group.do("fail-key", lambda: "recovered") == "recovered"


# ---------------------------------------------------------------------------
# 4. SQL-pushed 5-minute velocity bucketing vs Python reference
# ---------------------------------------------------------------------------
def test_sql_pushed_velocity_bucketing_matches_python_reference_and_fallbacks(
    seeded_db: Database,
) -> None:
    with seeded_db.transaction() as conn:
        student_row = conn.fetchone("SELECT id FROM users WHERE role = 'student' LIMIT 1")
        vol_row = conn.fetchone("SELECT id FROM users WHERE role = 'volunteer' LIMIT 1")
        game_rows = conn.fetchall("SELECT id FROM games ORDER BY id ASC LIMIT 4")
        assert student_row and vol_row and len(game_rows) >= 4
        sid = int(student_row["id"])
        vid = int(vol_row["id"])
        extra_bucket_game_id = conn.insert_and_get_id(
            "INSERT INTO games (name, category, winner_points, participant_points) VALUES (?, ?, 10, 5)",
            ("Velocity Extra Game", "General"),
        )
        game_ids = [int(r["id"]) for r in game_rows] + [extra_bucket_game_id]

        samples = [
            # Same 12:00 bucket across mixed valid ISO formats
            ("2026-12-27T12:01:10+00:00", 10, 1, "winner"),
            ("2026-12-27T12:04:59Z", 5, 1, "participant"),
            # Next 12:05 bucket including non-UTC offset (+05:30 -> 12:06Z)
            ("2026-12-27T17:36:00+05:30", 10, 1, "winner"),
            # Reversed row MUST be ignored
            ("2026-12-27T12:02:00+00:00", 99, 0, "winner"),
            # Later 12:15 bucket with SQLite space format
            ("2026-12-27 12:17:42", 5, 1, "participant"),
        ]
        for idx, (ts, pts, valid, res) in enumerate(samples):
            conn.execute(
                """
                INSERT INTO participations
                    (student_id, game_id, volunteer_id, result, points, is_valid, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, game_ids[idx], vid, res, pts, valid, ts),
            )

    with seeded_db.connection() as conn:
        sql_points = _query_velocity_points(
            conn,
            is_pg=False,
            valid_lit="1",
            bucket_mins=5,
            max_buckets=60,
            velocity_cls=VelocityPoint,
        )
        py_points = _bucket_velocity_python(
            conn,
            valid_lit="1",
            bucket_mins=5,
            max_buckets=60,
            velocity_cls=VelocityPoint,
        )
        assert sql_points == py_points
        assert [(p.bucket, p.count, p.points) for p in sql_points] == [
            ("2026-12-27T12:00:00Z", 2, 15),
            ("2026-12-27T12:05:00Z", 1, 10),
            ("2026-12-27T12:15:00Z", 1, 5),
        ]

        # Bounded max_buckets keeps only the most recent buckets in ascending order
        limited_sql = _query_velocity_points(
            conn,
            is_pg=False,
            valid_lit="1",
            bucket_mins=5,
            max_buckets=2,
            velocity_cls=VelocityPoint,
        )
        limited_py = _bucket_velocity_python(
            conn,
            valid_lit="1",
            bucket_mins=5,
            max_buckets=2,
            velocity_cls=VelocityPoint,
        )
        assert limited_sql == limited_py
        assert [p.bucket for p in limited_sql] == [
            "2026-12-27T12:05:00Z",
            "2026-12-27T12:15:00Z",
        ]

    # Legacy unparseable timestamp -> strftime('%s', ...) yields NULL -> Python fallback matches valid rows
    with seeded_db.transaction() as conn:
        extra_game_id = conn.insert_and_get_id(
            "INSERT INTO games (name, category, winner_points, participant_points) VALUES (?, ?, 10, 5)",
            ("Legacy Timestamp Game", "General"),
        )
        conn.execute(
            """
            INSERT INTO participations
                (student_id, game_id, volunteer_id, result, points, is_valid, created_at)
            VALUES (?, ?, ?, 'participant', 5, 1, 'not-a-valid-timestamp')
            """,
            (sid, extra_game_id, vid),
        )

    with seeded_db.connection() as conn:
        fallback_sql = _query_velocity_points(
            conn,
            is_pg=False,
            valid_lit="1",
            bucket_mins=5,
            max_buckets=60,
            velocity_cls=VelocityPoint,
        )
        assert fallback_sql == py_points


# ---------------------------------------------------------------------------
# 5. /api/live/graph-snapshot weak ETag + 304 Not Modified
# ---------------------------------------------------------------------------
def test_live_graph_snapshot_weak_etag_and_304(app_client) -> None:
    client, _app = app_client
    student_token = _login(client, "aarav@ait.edu")
    headers = _auth_headers(student_token)

    r1 = client.get("/api/live/graph-snapshot", headers={**headers, "Accept-Encoding": "gzip"})
    assert r1.status_code == 200, r1.text
    etag = r1.headers.get("etag")
    assert etag is not None and etag.startswith('W/"') and etag.endswith('"')

    # Matching weak ETag -> 304 with ETag preserved and empty body
    r_304 = client.get("/api/live/graph-snapshot", headers={**headers, "If-None-Match": etag})
    assert r_304.status_code == 304
    assert r_304.headers["etag"] == etag
    assert r_304.content == b""

    # Strong form (without W/), comma list, and wildcard '*' all match
    strong_etag = etag[2:]
    assert matches_if_none_match(strong_etag, etag) is True
    r_v1 = client.get(
        "/api/v1/live/graph-snapshot",
        headers={**headers, "If-None-Match": f'W/"deadbeef00000000", {strong_etag}'},
    )
    assert r_v1.status_code == 304
    r_star = client.get("/api/live/graph-snapshot", headers={**headers, "If-None-Match": "*"})
    assert r_star.status_code == 304

    # Non-matching ETag -> 200
    r_miss = client.get(
        "/api/live/graph-snapshot",
        headers={**headers, "If-None-Match": 'W/"0000000000000000"'},
    )
    assert r_miss.status_code == 200
    assert r_miss.headers["etag"] == etag


# ---------------------------------------------------------------------------
# 6. DistributedSessionStore + security.py integration (fake Redis)
# ---------------------------------------------------------------------------
def test_distributed_session_store_hit_revocation_epoch_audit_and_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_session_caches()
    monkeypatch.setenv("VERCEL", "1")
    fake_redis = _FakeRedisCache()
    SESSION_STORE.bind_cache(fake_redis)

    db = Database(f"sqlite:///{(tmp_path / 'dist_sess.db').as_posix()}")
    db.init_schema()
    cfg = Settings(
        environment="test",
        database_url=db.database_url,
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
    )
    try:
        with db.transaction() as conn:
            col_id = conn.insert_and_get_id(
                "INSERT INTO colleges (name, code, cc_code) VALUES (?, ?, ?)",
                ("Dist College", "DST", "DST-01"),
            )
            uid = conn.insert_and_get_id(
                """
                INSERT INTO users (email, password_hash, full_name, role, college_id, is_active)
                VALUES (?, ?, ?, 'student', ?, 1)
                """,
                ("dist@dst.edu", hash_password("StrongPass123!"), "Dist Student", col_id),
            )
            sess = create_session(conn, uid, cfg)

        token = create_access_token(
            user_id=uid,
            role="student",
            email="dist@dst.edu",
            settings=cfg,
            sid=sess.session_id,
        )

        # 1. Cold miss queries DB and populates Redis session key (even on Vercel!)
        db_hits = 0
        orig_connection = db.connection

        def _counting_connection():
            nonlocal db_hits
            db_hits += 1
            return orig_connection()

        monkeypatch.setattr(db, "connection", _counting_connection)

        u1 = authenticate_bearer_token(token, db, cfg)
        assert u1.id == uid
        assert db_hits == 1
        assert f"{SESSION_KEY_PREFIX}{sess.session_id}" in fake_redis.store

        # 2. Warm hit serves purely from Redis (0 DB queries!)
        u2 = authenticate_bearer_token(token, db, cfg)
        assert u2.id == uid and u2.email == "dist@dst.edu"
        assert db_hits == 1

        # 3. User-epoch bump forces DB re-check even when session key still exists in Redis
        SESSION_STORE.bump_user_epoch(uid)
        assert f"{USER_EPOCH_KEY_PREFIX}{uid}" in fake_redis.store
        first_epoch = fake_redis.store[f"{USER_EPOCH_KEY_PREFIX}{uid}"]
        # Immediate second bump stays strictly monotonic even inside the same millisecond
        SESSION_STORE.bump_user_epoch(uid)
        assert fake_redis.store[f"{USER_EPOCH_KEY_PREFIX}{uid}"] > first_epoch

        invalidate_user_auth_cache(uid)
        u3 = authenticate_bearer_token(token, db, cfg)
        assert u3.id == uid
        assert db_hits == 2

        # 4. Instant revocation tombstone deletes session key & returns 401 SESSION_REVOKED (0 DB hits!)
        invalidate_session_cache(sess.session_id, mark_revoked=True)
        assert f"{SESSION_KEY_PREFIX}{sess.session_id}" not in fake_redis.store
        assert fake_redis.store[f"{REVOKED_KEY_PREFIX}{sess.session_id}"] is True
        with pytest.raises(Exception) as exc_info:
            authenticate_bearer_token(token, db, cfg)
        assert getattr(exc_info.value, "status_code", None) == 401
        assert exc_info.value.detail["code"] == "SESSION_REVOKED"
        assert db_hits == 2

        # 5. Redis outage falls back cleanly without raising 500
        clear_session_caches()
        fake_redis.fail_next = True
        u_fallback = authenticate_bearer_token(token, db, cfg)
        assert u_fallback.id == uid
        assert db_hits == 3

        # 6. audit_mode caching works on Database, bypasses on DBConnection, and invalidates cleanly
        assert get_audit_mode_state(db) == {"enabled": False, "read_only_freeze": False}
        assert fake_redis.store[AUDIT_MODE_CACHE_KEY] == {"enabled": False, "read_only_freeze": False}
        db_hits_before = db_hits
        assert get_audit_mode_state(db) == {"enabled": False, "read_only_freeze": False}
        assert db_hits == db_hits_before

        # Inside DBConnection, read directly from DB (ignoring poisoned Redis entry)
        fake_redis.store[AUDIT_MODE_CACHE_KEY] = {"enabled": True, "read_only_freeze": True}
        with db.connection() as conn:
            assert get_audit_mode_state(conn) == {"enabled": False, "read_only_freeze": False}

        SESSION_STORE.invalidate_audit_mode()
        assert AUDIT_MODE_CACHE_KEY not in fake_redis.store

        # Inactive Redis store is strictly a no-op
        inactive_store = DistributedSessionStore(cache=CacheService(redis_url="", default_ttl=60))
        assert inactive_store.is_active is False
        assert inactive_store.get_cached_session(sess.session_id, uid) is None
        assert inactive_store.get_audit_mode() is None
    finally:
        SESSION_STORE.clear_cache()
        clear_session_caches()
        db.close()


# ---------------------------------------------------------------------------
# 7. /api/auth/colleges caching + ETag/304 + invalidation (incl. admin seam)
# ---------------------------------------------------------------------------
def test_auth_colleges_caching_etag_304_and_invalidation(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, app = app_client
    cache: CacheService = app.state.cache
    db: Database = app.state.db
    cache.invalidate_catalog_caches()

    db_queries = 0
    orig_connection = db.connection

    def _counting_conn():
        nonlocal db_queries
        db_queries += 1
        return orig_connection()

    monkeypatch.setattr(db, "connection", _counting_conn)

    # First call populates cache and returns weak ETag
    r1 = client.get("/api/auth/colleges")
    assert r1.status_code == 200, r1.text
    etag1 = r1.headers.get("etag")
    assert etag1 is not None and etag1.startswith('W/"')
    assert db_queries == 1
    assert cache.get_str(PUBLIC_COLLEGES_CACHE_KEY) is not None

    # Second call hits cache (0 new DB queries)
    r2 = client.get("/api/v1/auth/colleges")
    assert r2.status_code == 200
    assert r2.headers["etag"] == etag1
    assert db_queries == 1

    # Conditional GET returns 304 Not Modified
    r_304 = client.get("/api/auth/colleges", headers={"If-None-Match": etag1})
    assert r_304.status_code == 304
    assert r_304.headers["etag"] == etag1
    assert r_304.content == b""
    assert db_queries == 1

    # Restore real db.connection for login + admin mutation
    monkeypatch.setattr(db, "connection", orig_connection)
    admin_token = _login(client, "admin@envision.edu")
    admin_headers = _auth_headers(admin_token)

    # Admin creates a college -> invalidates PUBLIC_COLLEGES_CACHE_KEY immediately
    create_col = client.post(
        "/api/admin/colleges",
        headers=admin_headers,
        json={"name": "Hyperion Tech", "code": "HYP", "cc_code": "HYP-01"},
    )
    assert create_col.status_code == 201, create_col.text
    assert cache.get_str(PUBLIC_COLLEGES_CACHE_KEY) is None

    r3 = client.get("/api/auth/colleges")
    assert r3.status_code == 200
    etag2 = r3.headers["etag"]
    assert etag2 != etag1
    assert any(c["code"] == "HYP" for c in r3.json()["colleges"])

    # Admin creates a CC code (exercises integration seam in admin.py) -> invalidates catalog cache
    create_cc = client.post(
        "/api/admin/cc-codes",
        headers=admin_headers,
        json={"code": "CC-HYP-99", "college_name": "Hyperion Tech", "is_active": True},
    )
    assert create_cc.status_code == 201, create_cc.text
    assert cache.get_str(PUBLIC_COLLEGES_CACHE_KEY) is None

    r4 = client.get("/api/auth/colleges")
    assert r4.status_code == 200
    assert r4.headers["etag"] != etag2
    assert any(cc["code"] == "CC-HYP-99" for cc in r4.json()["cc_codes"])


# ---------------------------------------------------------------------------
# 8. PostgreSQL FOR UPDATE OF u & single-query volunteer assignment check
# ---------------------------------------------------------------------------
def test_qr_postgres_for_update_of_u_and_single_query_volunteer_check(
    seeded_db: Database,
    test_settings: Settings,
) -> None:
    # Verify PostgreSQL locking syntax uses FOR UPDATE OF u (never plain FOR UPDATE on LEFT JOIN)
    seen_sql: list[str] = []

    class _SpyPGConn:
        backend = "postgres"

        def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
            seen_sql.append(sql)
            return None

    res = resolve_and_verify_qr(
        _SpyPGConn(),  # type: ignore[arg-type]
        qr_token="STATIC-PG-TEST",
        settings=test_settings,
        allow_static=True,
        lock_student=True,
    )
    assert res.valid is False
    assert len(seen_sql) == 1
    assert "LEFT JOIN colleges c ON c.id = u.college_id" in seen_sql[0]
    assert seen_sql[0].endswith("FOR UPDATE OF u")

    # Verify volunteer assignment check executes exactly 1 SQL query
    with seeded_db.connection() as conn:
        vol_row = conn.fetchone("SELECT id FROM users WHERE email = 'volunteer1@envision.edu'")
        assert vol_row is not None
        vol_id = int(vol_row["id"])
        query_count = 0
        orig_fetchone = conn.fetchone

        def _counting_fetchone(sql: str, params: tuple[Any, ...] = ()):
            nonlocal query_count
            query_count += 1
            return orig_fetchone(sql, params)

        conn.fetchone = _counting_fetchone  # type: ignore[method-assign]
        game = verify_volunteer_game_assignment(conn, vol_id, 1)
        assert query_count == 1
        assert "assigned_volunteer_id" not in game
        assert int(game["id"]) == 1


# ---------------------------------------------------------------------------
# 9. L1 micro-cache & service worker route
# ---------------------------------------------------------------------------
def test_cache_service_l1_micro_cache_and_invalidation() -> None:
    """CacheService mirrors writes into L1 RAM, serves L1 hits without Redis GET, and clears both on delete."""

    class _FakeRedisClient:
        def __init__(self) -> None:
            self.store: dict[str, Any] = {}
            self.get_calls = 0
            self.setex_calls = 0
            self.delete_calls = 0

        def get(self, key: str) -> Any:
            self.get_calls += 1
            return self.store.get(key)

        def setex(self, key: str, ttl: int, value: Any) -> None:
            self.setex_calls += 1
            self.store[key] = value

        def delete(self, *keys: str) -> int:
            self.delete_calls += 1
            removed = 0
            for key in keys:
                if self.store.pop(key, None) is not None:
                    removed += 1
            return removed

    fake_redis = _FakeRedisClient()
    with patch.object(CacheService, "_try_connect_redis", return_value=None):
        cache = CacheService(redis_url="redis://fake:6379", default_ttl=60)
    cache._redis_client = fake_redis

    cache.set_json("k1", {"ok": True}, ttl_seconds=60, l1_ttl_seconds=5.0)
    assert fake_redis.setex_calls == 1
    assert "k1" in fake_redis.store

    assert cache.get_json("k1", l1_ttl_seconds=5.0) == {"ok": True}
    assert fake_redis.get_calls == 0

    cache.set_str("s1", "hello", ttl_seconds=60, l1_ttl_seconds=5.0)
    assert fake_redis.setex_calls == 2
    assert cache.get_str("s1", l1_ttl_seconds=5.0) == "hello"
    assert fake_redis.get_calls == 0

    cache.delete("k1", "s1")
    assert fake_redis.delete_calls == 1
    assert cache.get_json("k1", l1_ttl_seconds=5.0) is None
    assert cache.get_str("s1", l1_ttl_seconds=5.0) is None
    assert fake_redis.get_calls == 2


def test_service_worker_route_serves_js_with_no_cache(tmp_path: Path) -> None:
    """GET /sw.js serves the service worker JS with no-cache and Service-Worker-Allowed: /."""
    db_path = tmp_path / "sw_route.db"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        disable_challenge_for_tests=True,
    )
    app = create_app(settings=cfg, seed_on_startup=False, enable_rate_limit=False)
    try:
        with TestClient(app) as client:
            resp = client.get("/sw.js")
            assert resp.status_code == 200
            assert "application/javascript" in resp.headers.get("content-type", "")
            assert resp.headers.get("cache-control") == "no-cache"
            assert resp.headers.get("service-worker-allowed") == "/"
            assert ("envision-fast-" in resp.text or "caches.delete" in resp.text)
    finally:
        db = getattr(app.state, "db", None)
        if db is not None:
            db.close()
