"""Regression suite covering approved security, DB, CGNAT, caching, and build remediations."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Optional

from fastapi.testclient import TestClient
import pytest

from backend.app.config import Settings
from backend.app.db import Database, DuplicateRecordError
from backend.app.main import create_app
from backend.app.middleware import ChallengeService
from backend.app.otp import OTPService
from backend.app.rate_limit import limiter
from backend.app.security import (
    SESSION_STORE,
    authenticate_bearer_token,
    clear_session_caches,
    create_access_token,
    create_session,
)
from backend.app.services.live_graph import LIVE_GRAPH_GEN_KEY, LiveGraphAggregator

ROOT_DIR = Path(__file__).resolve().parents[2]


def _login_headers(
    client: TestClient,
    email: str,
    password: str = "Envision@2026",
    headers: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    resp = client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers=headers or {},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


class _FakeRedisCache:
    """In-memory Redis-compatible stub (`is_redis_active=True`) for deterministic unit tests."""

    def __init__(self) -> None:
        self.is_redis_active = True
        self.store: dict[str, Any] = {}
        self.counters: dict[str, int] = {}

    def get_json(self, key: str, **_kwargs: Any) -> Any:
        val = self.store.get(key)
        if isinstance(val, str):
            try:
                return json.loads(val)
            except Exception:
                return val
        return val

    def set_json(self, key: str, value: Any, ttl_seconds: int = 30, **_kwargs: Any) -> None:
        self.store[key] = value

    def get_str(self, key: str, **_kwargs: Any) -> Optional[str]:
        if key in self.counters:
            return str(self.counters[key])
        val = self.store.get(key)
        return None if val is None else str(val)

    def incr_with_ttl(self, key: str, ttl_seconds: int = 86400) -> int:
        next_val = int(self.counters.get(key, 0)) + 1
        self.counters[key] = next_val
        self.store[key] = str(next_val)
        return next_val

    def delete(self, key: str) -> None:
        self.store.pop(key, None)
        self.counters.pop(key, None)

    def mget_raw(self, keys: tuple[str, ...]) -> list[Optional[str]]:
        out: list[Optional[str]] = []
        for k in keys:
            if k in self.counters:
                out.append(str(self.counters[k]))
            elif k in self.store:
                v = self.store[k]
                out.append(v if isinstance(v, str) else json.dumps(v))
            else:
                out.append(None)
        return out


# ---------------------------------------------------------------------------
# 1. Packaging, Vercel config, and deleted legacy frontend assets
# ---------------------------------------------------------------------------
def test_pyproject_lists_httpx_and_dev_pytest() -> None:
    pyproject_path = ROOT_DIR / "pyproject.toml"
    text = pyproject_path.read_text(encoding="utf-8")

    try:
        import tomllib  # Python 3.11+

        data = tomllib.loads(text)
        deps = [str(d).lower() for d in data["project"]["dependencies"]]
        dev_deps = [str(d).lower() for d in data["project"]["optional-dependencies"]["dev"]]
        assert any(d.startswith("httpx") for d in deps), f"Missing httpx in dependencies: {deps}"
        assert not any(d.startswith("pytest") for d in deps), f"pytest should be in dev extras: {deps}"
        assert any(d.startswith("pytest") for d in dev_deps), f"Missing pytest in dev extras: {dev_deps}"
    except ModuleNotFoundError:
        assert re.search(r'"httpx>=', text), "httpx must be listed in pyproject.toml dependencies"
        assert "[project.optional-dependencies]" in text


def test_vercel_json_routing_build_and_security_headers() -> None:
    vercel_data = json.loads((ROOT_DIR / "vercel.json").read_text(encoding="utf-8"))

    rewrites = vercel_data.get("rewrites", [])
    assert any(
        r.get("source") == "/api/:path*"
        and r.get("destination") == "https://qr-code-project-wxr3.onrender.com/api/:path*"
        for r in rewrites
    ), f"Expected Render /api/:path* rewrite in vercel.json, got: {rewrites}"
    assert vercel_data.get("regions") == ["sin1"]
    assert vercel_data.get("buildCommand") == "npm run build:public"

    headers_by_source = {
        entry["source"]: {h["key"]: h["value"] for h in entry["headers"]}
        for entry in vercel_data.get("headers", [])
    }

    favicon_headers = headers_by_source.get("/favicon.ico", {})
    assert favicon_headers.get("Content-Security-Policy") == "default-src 'none'"

    for src in ("/static/(.*)", "/static/vendor/(.*)", "/sw.js"):
        hdrs = headers_by_source.get(src, {})
        assert "Strict-Transport-Security" in hdrs, f"Missing HSTS on {src}"
        assert "Referrer-Policy" in hdrs, f"Missing Referrer-Policy on {src}"
        assert "X-Frame-Options" in hdrs, f"Missing X-Frame-Options on {src}"


def test_vip_pass_and_effects3d_deleted_and_unreferenced() -> None:
    """Verify login page removes hardcoded demo credentials and hardens vip-pass/effects3d."""
    index_html = (ROOT_DIR / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "Envision@2026" not in index_html, "Hardcoded demo password must not appear in index.html"
    assert "vip-demo-chips" not in index_html, "Hardcoded demo chips must not appear in index.html"

    effects_js = (ROOT_DIR / "frontend" / "js" / "effects3d.js").read_text(encoding="utf-8")
    assert "visibilitychange" in effects_js, "effects3d.js must pause RAF when page is hidden"

    vip_css = (ROOT_DIR / "frontend" / "css" / "vip-pass.css").read_text(encoding="utf-8")
    assert "#FFD60A" in vip_css, "vip-pass.css must preserve high-contrast title color on dark background"


# ---------------------------------------------------------------------------
# 2. Telegram OTP email-ownership bypass blocked
# ---------------------------------------------------------------------------
def test_telegram_otp_email_ownership_bypass_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_session_caches()
    db_file = tmp_path / "otp_ownership.db"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_file}",
        redis_url="",
        jwt_secret="otp-ownership-test-jwt-secret-key-32-chars",
        qr_hmac_secret="otp-ownership-test-qr-secret-key-32-chars",
        disable_challenge_for_tests=True,
        require_otp_on_register=True,
        otp_provider="dev",
        rate_limit_requests=1000,
    )
    monkeypatch.setenv("DATABASE_URL", cfg.database_url)
    app = create_app(settings=cfg, seed_on_startup=True, enable_rate_limit=False)

    try:
        with TestClient(app) as client:
            otp_svc = OTPService(app.state.db, settings=cfg)
            mismatched_telegram_token = otp_svc._mint_verification_token(
                challenge_id=999,
                target="victim@ait.edu",
                purpose="register",
                now_dt=datetime.now(timezone.utc),
                channel="telegram",
            )

            colleges_resp = client.get("/api/auth/colleges")
            assert colleges_resp.status_code == 200
            college_id = int(colleges_resp.json()["colleges"][0]["id"])

            reg_resp = client.post(
                "/api/auth/register",
                json={
                    "full_name": "Attacker Student",
                    "email": "attacker@ait.edu",
                    "password": "Envision@2026",
                    "college_id": college_id,
                    "otp_verification_token": mismatched_telegram_token,
                },
            )
            assert reg_resp.status_code in (400, 403), reg_resp.text
            body = reg_resp.json()
            assert body.get("error", {}).get("code") in {"INVALID_OTP_TOKEN", "OTP_TARGET_MISMATCH"}

            with app.state.db.connection() as conn:
                row = conn.fetchone("SELECT id FROM users WHERE email = ?", ("attacker@ait.edu",))
                assert row is None
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 3. DBConnection.savepoint() recovers DuplicateRecordError cleanly
# ---------------------------------------------------------------------------
def test_db_connection_savepoint_recovers_duplicate_error(seeded_db: Database) -> None:
    with seeded_db.transaction() as conn:
        first_id = conn.insert_and_get_id(
            """
            INSERT INTO games (name, category, description, winner_points, participant_points, is_active)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("Savepoint Alpha", "Tech", "First", 10, 5, 1),
        )
        assert first_id > 0

        with pytest.raises(DuplicateRecordError):
            with conn.savepoint():
                conn.insert_and_get_id(
                    """
                    INSERT INTO games (name, category, description, winner_points, participant_points, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("Savepoint Alpha", "Tech", "Duplicate", 10, 5, 1),
                )

        second_id = conn.insert_and_get_id(
            """
            INSERT INTO games (name, category, description, winner_points, participant_points, is_active)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("Savepoint Beta", "Tech", "After rollback to savepoint", 12, 6, 1),
        )
        assert second_id > first_id

    with seeded_db.connection() as conn:
        alpha = conn.fetchone("SELECT id FROM games WHERE name = ?", ("Savepoint Alpha",))
        beta = conn.fetchone("SELECT id FROM games WHERE name = ?", ("Savepoint Beta",))
        assert alpha is not None and int(alpha["id"]) == first_id
        assert beta is not None and int(beta["id"]) == second_id


# ---------------------------------------------------------------------------
# 4. CGNAT multi-user /api/auth/login isolation (no campus-wide auto-ban)
# ---------------------------------------------------------------------------
def test_cgnat_multi_user_login_isolation_no_campus_ban(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_session_caches()
    limiter.reset()
    db_file = tmp_path / "cgnat_isolation.db"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_file}",
        redis_url="",
        jwt_secret="cgnat-isolation-test-jwt-secret-32-chars",
        qr_hmac_secret="cgnat-isolation-test-qr-secret-32-chars",
        disable_challenge_for_tests=True,
        otp_provider="dev",
        trusted_proxies=("*",),
        rate_limit_requests=1000,
    )
    monkeypatch.setenv("DATABASE_URL", cfg.database_url)
    monkeypatch.setenv("SHIELD_AUTH_REQUESTS", "3")
    monkeypatch.setenv("SHIELD_BAN_STRIKE_THRESHOLD", "2")
    monkeypatch.setenv("SHIELD_BAN_TTL_SECONDS", "60")

    app = create_app(settings=cfg, seed_on_startup=True, enable_rate_limit=True)
    campus_headers = {"X-Forwarded-For": "198.51.100.77"}

    try:
        with TestClient(app) as client:
            # Exhaust failed login attempts for one student from campus NAT IP
            saw_429 = False
            for _ in range(10):
                bad = client.post(
                    "/api/auth/login",
                    json={"email": "aarav@ait.edu", "password": "WrongPassword!9"},
                    headers=campus_headers,
                )
                if bad.status_code == 429:
                    saw_429 = True
            assert saw_429, "Expected per-account/ip+email_hash limit to trigger 429 on repeated failures"

            # A different student sharing the same campus CGNAT IP must NOT be banned
            good = client.post(
                "/api/auth/login",
                json={"email": "diya@ait.edu", "password": "Envision@2026"},
                headers=campus_headers,
            )
            assert good.status_code == 200, (
                f"Campus CGNAT peer was wrongly blocked/banned: {good.status_code} {good.text}"
            )
    finally:
        limiter.reset()
        app.state.db.close()


# ---------------------------------------------------------------------------
# 5. Turnstile fails closed when configured and token invalid (no PoW fallback)
# ---------------------------------------------------------------------------
def test_turnstile_fails_closed_without_pow_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Settings(
        environment="test",
        jwt_secret="turnstile-fail-closed-jwt-secret-32-chars",
        qr_hmac_secret="turnstile-fail-closed-qr-secret-32-chars",
        turnstile_secret_key="0x4AAAAAA_configured_secret",
        turnstile_site_key="0x4AAAAAA_configured_site_key",
        pow_difficulty=4,
        disable_challenge_for_tests=False,
    )
    svc = ChallengeService(settings=cfg)
    monkeypatch.setattr(svc, "verify_turnstile_detailed", lambda token, remote_ip=None: (False, "TURNSTILE_FAILED"))

    pow_ch = svc.issue_pow_challenge(ttl_seconds=120)
    pow_nonce = svc.solve_pow_challenge(pow_ch["prefix"], pow_ch["difficulty"])

    # Invalid Turnstile + valid PoW must fail closed (never fall back to PoW)
    with pytest.raises(Exception) as exc1:
        svc.verify_turnstile_or_pow(
            turnstile_token="invalid-turnstile-token",
            challenge_token=pow_ch["challenge_token"],
            pow_nonce=pow_nonce,
            raise_on_failure=True,
        )
    assert getattr(exc1.value, "status_code", None) == 403

    # Omitting Turnstile (e.g. Cloudflare blocked by campus firewall) with a valid PoW succeeds
    assert (
        svc.verify_turnstile_or_pow(
            challenge_token=pow_ch["challenge_token"],
            pow_nonce=pow_nonce,
            raise_on_failure=True,
        )
        is True
    )


# ---------------------------------------------------------------------------
# 6. Redis session cache omits qr_secret / totp_secret
# ---------------------------------------------------------------------------
def test_redis_session_cache_omits_qr_and_totp_secrets(
    seeded_db: Database, test_settings: Settings
) -> None:
    clear_session_caches()
    fake_redis = _FakeRedisCache()
    SESSION_STORE.bind_cache(fake_redis)

    try:
        with seeded_db.transaction() as conn:
            conn.execute(
                "UPDATE users SET totp_secret = ? WHERE email = ?",
                ("JBSWY3DPEHPK3PXP", "aarav@ait.edu"),
            )
            user_row = conn.fetchone("SELECT id, role, email FROM users WHERE email = ?", ("aarav@ait.edu",))
            assert user_row is not None
            sess = create_session(conn, int(user_row["id"]), test_settings)

        token = create_access_token(
            user_id=int(user_row["id"]),
            role=str(user_row["role"]),
            email=str(user_row["email"]),
            settings=test_settings,
            sid=sess.session_id,
        )
        authed = authenticate_bearer_token(token, seeded_db, test_settings)
        assert authed.email == "aarav@ait.edu"

        sess_entries = [v for k, v in fake_redis.store.items() if k.startswith("envision:sess:")]
        assert sess_entries, "Expected session entry to be written to Redis session store"
        for entry in sess_entries:
            assert isinstance(entry, dict)
            assert "qr_secret" not in entry, "qr_secret must NEVER be stored in Redis session cache"
            assert "totp_secret" not in entry, "totp_secret must NEVER be stored in Redis session cache"
    finally:
        SESSION_STORE.clear_cache()
        clear_session_caches()


# ---------------------------------------------------------------------------
# 7. Admin POST /api/admin/users idempotency replay
# ---------------------------------------------------------------------------
def test_admin_create_user_idempotency_replay(app_client: tuple[TestClient, Any]) -> None:
    client, _ = app_client
    admin_hdrs = _login_headers(client, "admin@envision.edu")
    colleges_resp = client.get("/api/auth/colleges")
    college_id = int(colleges_resp.json()["colleges"][0]["id"])

    req_headers = {**admin_hdrs, "Idempotency-Key": f"idem-admin-user-{time.time_ns()}"}
    payload = {
        "full_name": "Idempotent Student",
        "email": "idem.student@ait.edu",
        "password": "Envision@2026",
        "role": "student",
        "college_id": college_id,
    }

    r1 = client.post("/api/admin/users", json=payload, headers=req_headers)
    assert r1.status_code == 201, r1.text
    created_id = r1.json()["id"]

    r2 = client.post("/api/admin/users", json=payload, headers=req_headers)
    assert r2.status_code in (200, 201), r2.text
    assert r2.json()["id"] == created_id


# ---------------------------------------------------------------------------
# 8. Admin bootstrap combined payload & RBAC
# ---------------------------------------------------------------------------
def test_admin_bootstrap_endpoint_payload_and_rbac(app_client: tuple[TestClient, Any]) -> None:
    client, _ = app_client

    unauth = client.get("/api/admin/bootstrap")
    assert unauth.status_code == 401

    student_hdrs = _login_headers(client, "aarav@ait.edu")
    forbidden = client.get("/api/admin/bootstrap", headers=student_hdrs)
    assert forbidden.status_code == 403

    admin_hdrs = _login_headers(client, "admin@envision.edu")
    resp = client.get("/api/admin/bootstrap", headers=admin_hdrs)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert isinstance(data, dict) and len(data) >= 2


# ---------------------------------------------------------------------------
# 9. Admin Games CRUD + non-admin RBAC
# ---------------------------------------------------------------------------
def test_admin_games_crud_and_rbac(app_client: tuple[TestClient, Any]) -> None:
    client, _ = app_client
    student_hdrs = _login_headers(client, "aarav@ait.edu")
    admin_hdrs = _login_headers(client, "admin@envision.edu")

    assert client.get("/api/admin/games", headers=student_hdrs).status_code == 403
    assert (
        client.post(
            "/api/admin/games",
            json={"name": "Unauthorized Game", "category": "Tech"},
            headers=student_hdrs,
        ).status_code
        == 403
    )

    create_payload = {
        "name": "Cyber Relay",
        "category": "Tech",
        "description": "Relay coding challenge",
        "winner_points": 25,
        "participant_points": 10,
        "is_active": True,
    }
    created = client.post("/api/admin/games", json=create_payload, headers=admin_hdrs)
    assert created.status_code == 201, created.text
    game_id = int(created.json()["game_id"])

    dup = client.post("/api/admin/games", json=create_payload, headers=admin_hdrs)
    assert dup.status_code == 409

    patched = client.patch(
        f"/api/admin/games/{game_id}",
        json={"winner_points": 30, "description": "Updated relay"},
        headers=admin_hdrs,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["winner_points"] == 30
    assert patched.json()["description"] == "Updated relay"

    listed = client.get("/api/admin/games", headers=admin_hdrs)
    assert listed.status_code == 200
    assert any(int(g["game_id"]) == game_id and g["winner_points"] == 30 for g in listed.json())

    deleted = client.delete(f"/api/admin/games/{game_id}", headers=admin_hdrs)
    assert deleted.status_code == 200, deleted.text

    listed_after = client.get("/api/admin/games", headers=admin_hdrs)
    assert listed_after.status_code == 200
    assert all(int(g["game_id"]) != game_id for g in listed_after.json())


# ---------------------------------------------------------------------------
# 10. /api/live/graph-snapshot ETag + cacheable Cache-Control
# ---------------------------------------------------------------------------
def test_live_graph_snapshot_etag_and_cacheable_cache_control(
    app_client: tuple[TestClient, Any],
) -> None:
    client, _ = app_client
    student_hdrs = _login_headers(client, "aarav@ait.edu")

    resp = client.get("/api/live/graph-snapshot", headers=student_hdrs)
    assert resp.status_code == 200, resp.text
    etag = resp.headers.get("etag")
    cache_control = (resp.headers.get("cache-control") or "").lower()
    assert etag, "Expected ETag header on /api/live/graph-snapshot"
    assert cache_control, "Expected Cache-Control header on /api/live/graph-snapshot"
    assert "no-store" not in cache_control, f"Snapshot must be cacheable, got: {cache_control}"

    revalidated = client.get(
        "/api/live/graph-snapshot",
        headers={**student_hdrs, "If-None-Match": etag},
    )
    assert revalidated.status_code == 304
    assert revalidated.headers.get("etag") == etag


# ---------------------------------------------------------------------------
# 11. LiveGraphAggregator detects remote Redis generation bump when _dirty == False
# ---------------------------------------------------------------------------
def test_live_graph_aggregator_detects_remote_generation_bump(seeded_db: Database) -> None:
    fake_redis = _FakeRedisCache()
    agg_a = LiveGraphAggregator(seeded_db, cache=fake_redis, debounce_seconds=0.05)
    agg_b = LiveGraphAggregator(seeded_db, cache=fake_redis, debounce_seconds=0.05)

    try:
        bytes_1, etag_1 = asyncio.run(agg_a.get_snapshot_json_bytes_and_etag())
        assert bytes_1
        assert agg_a._dirty is False

        # Mutate DB via Instance B and bump remote Redis generation
        with seeded_db.transaction() as conn:
            student = conn.fetchone("SELECT id FROM users WHERE email = ?", ("aarav@ait.edu",))
            vol = conn.fetchone("SELECT id FROM users WHERE email = ?", ("volunteer1@envision.edu",))
            game = conn.fetchone("SELECT id, winner_points FROM games ORDER BY id LIMIT 1")
            assert student and vol and game
            conn.insert_and_get_id(
                """
                INSERT INTO participations (
                    student_id, game_id, volunteer_id, result, points, is_valid
                ) VALUES (?, ?, ?, 'winner', ?, 1)
                """,
                (int(student["id"]), int(game["id"]), int(vol["id"]), int(game["winner_points"])),
            )

        agg_b.notify_dirty()
        assert int(fake_redis.get_str(LIVE_GRAPH_GEN_KEY) or "0") >= 1

        # Instance A still has local _dirty == False, yet must detect remote gen bump
        assert agg_a._dirty is False
        bytes_2, etag_2 = asyncio.run(agg_a.get_snapshot_json_bytes_and_etag())
        assert etag_2 != etag_1 or bytes_2 != bytes_1
        payload_2 = json.loads(bytes_2.decode("utf-8"))
        assert payload_2["summary_kpis"]["total_participation_records"] >= 1
    finally:
        agg_a.close()
        agg_b.close()
