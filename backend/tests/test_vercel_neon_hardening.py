"""Regression tests for Vercel Serverless, Neon -pooler, PoW/Turnstile, and refresh hardening."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from backend.app.config import Settings, get_settings, is_serverless_runtime
from backend.app.db import DBConnection, Database, _normalize_postgres_url, select_for_update
from backend.app.main import create_app
from backend.app.middleware import ChallengeService
from backend.app.rate_limit import BoundedTokenBucketShield, _storage_uri, limiter
from backend.app.routers.auth import _is_https_request
from backend.app.schemas import AuditLogItem
from backend.app.security import (
    authenticate_bearer_token,
    clear_session_caches,
    create_access_token,
    create_session,
    hash_password,
    rotate_refresh_session,
    verify_and_upgrade_user_password,
    verify_password,
)
from backend.app.services.live_graph import LIVE_GRAPH_CACHE_KEY, LiveGraphAggregator
from backend.app.services.reset_service import (
    ROOT_DIR as RESET_ROOT_DIR,
    _resolve_backup_dir,
)


def test_vercel_fail_fast_requires_strong_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """When VERCEL=1, Settings must fail fast if JWT_SECRET or QR_HMAC_SECRET are missing/weak."""
    monkeypatch.setenv("VERCEL", "1")
    assert is_serverless_runtime() is True

    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(
            environment="dev",
            jwt_secret="",
            qr_hmac_secret="q" * 48,
        )

    with pytest.raises(ValueError, match="QR_HMAC_SECRET"):
        Settings(
            environment="dev",
            jwt_secret="j" * 48,
            qr_hmac_secret="short",
        )

    cfg = Settings(
        environment="prod",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        require_otp_on_register=False,
        otp_provider="dev",
    )
    assert cfg.is_prod is True
    assert cfg.require_otp_on_register is False


def test_neon_pooler_url_omits_statement_timeout_and_enforces_sslmode() -> None:
    """Neon -pooler URLs must enforce sslmode=require without unsupported statement_timeout option."""
    raw = "postgres://user:pass@ep-demo-pooler.us-east-2.aws.neon.tech/envision"
    normalized = _normalize_postgres_url(raw)
    assert normalized.startswith("postgresql://")
    assert "sslmode=require" in normalized
    assert "statement_timeout" not in normalized


def test_structured_pow_error_codes_and_cross_instance_hmac_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """ChallengeService emits distinct POW_* codes and detects cross-instance secret mismatch."""
    cfg_a = Settings(
        environment="test",
        jwt_secret="instance-a-secret-with-at-least-32-chars",
        qr_hmac_secret="q" * 48,
        pow_difficulty=6,
        disable_challenge_for_tests=False,
    )
    cfg_b = Settings(
        environment="test",
        jwt_secret="instance-b-different-secret-32-plus-chars",
        qr_hmac_secret="q" * 48,
        pow_difficulty=6,
        disable_challenge_for_tests=False,
    )
    svc_a = ChallengeService(settings=cfg_a)
    svc_b = ChallengeService(settings=cfg_b)

    # POW_MISSING
    with pytest.raises(HTTPException) as exc_missing:
        svc_a.verify_turnstile_or_pow(raise_on_failure=True)
    assert exc_missing.value.status_code == 403
    assert exc_missing.value.detail["code"] == "POW_MISSING"

    ch = svc_a.issue_pow_challenge(ttl_seconds=120)
    nonce = svc_a.solve_pow_challenge(ch["prefix"], ch["difficulty"])

    # POW_INVALID_NONCE
    with pytest.raises(HTTPException) as exc_nonce:
        svc_a.verify_turnstile_or_pow(
            challenge_token=ch["challenge_token"],
            pow_nonce="not-a-valid-solution-nonce",
            raise_on_failure=True,
        )
    assert exc_nonce.value.detail["code"] == "POW_INVALID_NONCE"

    # Cross-instance HMAC mismatch -> POW_BAD_SIGNATURE
    with pytest.raises(HTTPException) as exc_sig:
        svc_b.verify_turnstile_or_pow(
            challenge_token=ch["challenge_token"],
            pow_nonce=nonce,
            raise_on_failure=True,
        )
    assert exc_sig.value.detail["code"] == "POW_BAD_SIGNATURE"

    # Valid once, then POW_REPLAYED on reuse
    assert svc_a.verify_turnstile_or_pow(
        challenge_token=ch["challenge_token"],
        pow_nonce=nonce,
        raise_on_failure=True,
    ) is True
    with pytest.raises(HTTPException) as exc_replay:
        svc_a.verify_turnstile_or_pow(
            challenge_token=ch["challenge_token"],
            pow_nonce=nonce,
            raise_on_failure=True,
        )
    assert exc_replay.value.detail["code"] == "POW_REPLAYED"


def test_refresh_reuse_grace_window_prevents_multi_tab_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Near-simultaneous tab refresh succeeds within grace window; delayed replay revokes all sessions."""
    clear_session_caches()
    db_path = tmp_path / "grace.db"
    db = Database(f"sqlite:///{db_path.as_posix()}")
    db.init_schema()
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        refresh_reuse_grace_seconds=10,
    )
    try:
        with db.transaction() as conn:
            col_id = conn.insert_and_get_id(
                "INSERT INTO colleges (name, code, cc_code) VALUES (?, ?, ?)",
                ("Grace College", "GRC", "GRC-01"),
            )
            uid = conn.insert_and_get_id(
                """
                INSERT INTO users (email, password_hash, full_name, role, college_id, is_active)
                VALUES (?, ?, ?, 'student', ?, 1)
                """,
                ("tabuser@grace.edu", hash_password("StrongPass123!"), "Tab User", col_id),
            )
            sess = create_session(conn, uid, cfg)

        # Tab 1 rotates first
        rot1 = rotate_refresh_session(db, sess.refresh_token, cfg)
        assert rot1.session_id != sess.session_id

        # Tab 2 races immediately with the just-rotated token -> honored within grace window
        rot2 = rotate_refresh_session(db, sess.refresh_token, cfg)
        assert rot2.user.id == uid
        assert rot2.access_token

        # Outside grace window (0s), replaying old token triggers full revocation
        strict_cfg = Settings(
            environment="test",
            database_url=f"sqlite:///{db_path.as_posix()}",
            jwt_secret="j" * 48,
            qr_hmac_secret="q" * 48,
            refresh_reuse_grace_seconds=0,
        )
        with pytest.raises(HTTPException) as exc:
            rotate_refresh_session(db, sess.refresh_token, strict_cfg)
        assert exc.value.status_code == 401
        assert exc.value.detail["code"] == "SESSION_REVOKED"
    finally:
        db.close()


def test_comma_separated_x_forwarded_proto_sets_https() -> None:
    """_is_https_request must inspect the first proto token in comma-separated X-Forwarded-Proto."""
    req_https = SimpleNamespace(
        url=SimpleNamespace(scheme="http"),
        headers={"x-forwarded-proto": "https, http"},
    )
    req_http = SimpleNamespace(
        url=SimpleNamespace(scheme="http"),
        headers={"x-forwarded-proto": "http, https"},
    )
    assert _is_https_request(req_https) is True
    assert _is_https_request(req_http) is False


def test_serverless_health_and_audit_log_entity_id_and_vercel_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Health exposes serverless_polling=true on Vercel, AuditLogItem accepts int|str, and vercel.json is valid."""
    monkeypatch.setenv("VERCEL", "1")
    db_path = tmp_path / "serverless.db"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        disable_challenge_for_tests=True,
    )
    app = create_app(settings=cfg, seed_on_startup=False, enable_rate_limit=False)
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["serverless_polling"] is True

    # AuditLogItem accepts both string and integer entity_id
    item_str = AuditLogItem(
        id=1,
        request_id="req_1",
        actor_role="admin",
        action="SIGN_OUT",
        entity_type="session",
        entity_id="sess_abc123",
        outcome="success",
        created_at="2026-12-26T00:00:00Z",
    )
    item_int = AuditLogItem(
        id=2,
        request_id="req_2",
        actor_role="admin",
        action="VERIFY",
        entity_type="participation",
        entity_id=42,
        outcome="success",
        created_at="2026-12-26T00:00:00Z",
    )
    assert item_str.entity_id == "sess_abc123"
    assert item_int.entity_id == 42

    # vercel.json bundles schema.sql and frontend/** using a Vercel glob string
    vercel_cfg = json.loads(Path("vercel.json").read_text(encoding="utf-8"))
    fn = vercel_cfg["functions"]["backend/app/main.py"]
    assert isinstance(fn["includeFiles"], str)
    assert "database/schema.sql" in fn["includeFiles"]
    assert "frontend/**" in fn["includeFiles"]


def test_reset_backup_dir_uses_tempdir_on_vercel(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Vercel, reset backups must resolve under tempdir rather than read-only ROOT_DIR/backups."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("ENVISION_BACKUP_DIR", raising=False)
    cfg = Settings(environment="test", jwt_secret="j" * 48, qr_hmac_secret="q" * 48)
    fake_db = SimpleNamespace(is_postgres=True)

    backup_dir = _resolve_backup_dir(fake_db, cfg)  # type: ignore[arg-type]
    tmp_root = Path(tempfile.gettempdir()).resolve()
    resolved = backup_dir.resolve()
    assert resolved != (RESET_ROOT_DIR / "backups").resolve()
    assert tmp_root in resolved.parents or resolved == tmp_root


def test_cold_start_skips_postgres_init_schema_on_vercel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lifespan skips Postgres init_schema on Vercel unless RUN_MIGRATIONS_ON_STARTUP=true."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("RUN_MIGRATIONS_ON_STARTUP", raising=False)

    instances: list[Any] = []

    class _FakePostgresDB:
        is_postgres = True
        backend = "postgres"

        def __init__(self, database_url: str) -> None:
            self.database_url = database_url
            self.init_calls: list[Any] = []
            self.closed = False

        def init_schema(self, postgres_schema_sql: str | None = None) -> None:
            self.init_calls.append(postgres_schema_sql)

        def ping(self) -> bool:
            return True

        @contextmanager
        def connection(self):
            yield SimpleNamespace(fetchone=lambda *args, **kwargs: None)

        def close(self) -> None:
            self.closed = True

    def _make_fake_db(database_url: str) -> _FakePostgresDB:
        inst = _FakePostgresDB(database_url)
        instances.append(inst)
        return inst

    monkeypatch.setattr("backend.app.main.Database", _make_fake_db)

    cfg = Settings(
        environment="test",
        database_url="postgresql://testuser@ep-x-pooler.us-east-1.aws.neon.tech/neondb",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        disable_challenge_for_tests=True,
    )

    app_default = create_app(settings=cfg, seed_on_startup=False, enable_rate_limit=False)
    with TestClient(app_default):
        pass
    assert len(instances) == 1
    assert instances[0].init_calls == []
    assert instances[0].closed is True

    monkeypatch.setenv("RUN_MIGRATIONS_ON_STARTUP", "true")
    app_migrate = create_app(settings=cfg, seed_on_startup=False, enable_rate_limit=False)
    with TestClient(app_migrate):
        pass
    assert len(instances) == 2
    assert len(instances[1].init_calls) == 1
    assert instances[1].closed is True


def test_db_pool_serverless_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Vercel, Database configures a small, fast-recycling ConnectionPool for Neon -pooler."""
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("DB_POOL_MIN_SIZE", raising=False)
    monkeypatch.delenv("DB_POOL_MAX_SIZE", raising=False)

    captured_pool_args: dict[str, Any] = {}

    class _FakeConnectionPool:
        @staticmethod
        def check_connection(conn: Any) -> None:
            return None

        def __init__(self, **kwargs: Any) -> None:
            captured_pool_args.update(kwargs)

        def close(self) -> None:
            return None

    monkeypatch.setattr("backend.app.db.psycopg", SimpleNamespace())
    monkeypatch.setattr("backend.app.db.ConnectionPool", _FakeConnectionPool)

    db = Database("postgresql://testuser@ep-x-pooler.us-east-1.aws.neon.tech/neondb")
    try:
        assert captured_pool_args["min_size"] == 0
        assert captured_pool_args["max_size"] == 2
        assert captured_pool_args["max_idle"] == 30
        assert captured_pool_args["max_lifetime"] == 180
        assert captured_pool_args["kwargs"]["prepare_threshold"] is None
    finally:
        db.close()


def test_serverless_rate_limit_nat_friendly_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rate limit shield widens auth and strike defaults on Vercel to avoid campus-NAT lockouts."""
    monkeypatch.delenv("SHIELD_AUTH_REQUESTS", raising=False)
    monkeypatch.delenv("SHIELD_BAN_STRIKE_THRESHOLD", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_ENV", raising=False)

    local_cfg = Settings(environment="test", jwt_secret="j" * 48, qr_hmac_secret="q" * 48)
    local_shield = BoundedTokenBucketShield.from_settings(local_cfg)
    assert local_shield.auth_rule.max_requests == 5
    assert local_shield.ban_strike_threshold == 5

    monkeypatch.setenv("VERCEL", "1")
    vercel_cfg = Settings(environment="test", jwt_secret="j" * 48, qr_hmac_secret="q" * 48)
    vercel_shield = BoundedTokenBucketShield.from_settings(vercel_cfg)
    assert vercel_shield.auth_rule.max_requests == 60
    assert vercel_shield.ban_strike_threshold == 25


def test_serverless_bypasses_active_session_ram_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Vercel, authenticate_bearer_token must bypass RAM cache so cross-lambda revocations apply."""
    clear_session_caches()
    monkeypatch.setenv("VERCEL", "1")
    db_path = tmp_path / "serverless_auth.db"
    db = Database(f"sqlite:///{db_path.as_posix()}")
    db.init_schema()
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_path.as_posix()}",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
    )
    try:
        with db.transaction() as conn:
            col_id = conn.insert_and_get_id(
                "INSERT INTO colleges (name, code, cc_code) VALUES (?, ?, ?)",
                ("Cache College", "CCH", "CCH-01"),
            )
            uid = conn.insert_and_get_id(
                """
                INSERT INTO users (email, password_hash, full_name, role, college_id, is_active)
                VALUES (?, ?, ?, 'student', ?, 1)
                """,
                ("serverless@cache.edu", hash_password("StrongPass123!"), "Serverless User", col_id),
            )
            sess = create_session(conn, uid, cfg)

        token = create_access_token(
            user_id=uid,
            role="student",
            email="serverless@cache.edu",
            settings=cfg,
            sid=sess.session_id,
        )

        # First call succeeds (would populate active session RAM cache outside serverless)
        authed = authenticate_bearer_token(token, db, cfg)
        assert authed.id == uid
        assert authed.session_id == sess.session_id

        # Simulate revocation on another Vercel lambda without calling invalidate_session_cache()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), sess.session_id),
            )

        with pytest.raises(HTTPException) as exc:
            authenticate_bearer_token(token, db, cfg)
        assert exc.value.status_code == 401
        assert exc.value.detail["code"] == "SESSION_REVOKED"
    finally:
        clear_session_caches()
        db.close()


def test_admin_js_serverless_polling_guards_present() -> None:
    """admin.js must handle serverless_polling from /api/health and SSE, and avoid refresh in es.onerror."""
    admin_js_path = Path(__file__).resolve().parents[2] / "frontend" / "js" / "admin.js"
    content = admin_js_path.read_text(encoding="utf-8")

    # Expect handling for both /api/health field and SSE event name
    assert content.count("serverless_polling") >= 2

    match = re.search(r"es\.onerror\s*=[^{]*\{", content)
    assert match is not None, "Expected es.onerror handler in frontend/js/admin.js"
    start = match.end() - 1
    depth = 0
    end = start
    for idx in range(start, len(content)):
        ch = content[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    assert depth == 0 and end > start, "Unbalanced braces in es.onerror block"
    onerror_block = content[start:end]
    assert "tryRefreshSession(" not in onerror_block


def test_settings_resolves_kv_url_and_upstash_redis_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_settings resolves redis_url from REDIS_URL, falling back to KV_URL then UPSTASH_REDIS_URL."""
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("KV_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_URL", raising=False)
    assert get_settings(env_file=None).redis_url == ""

    monkeypatch.setenv("UPSTASH_REDIS_URL", "rediss://upstash.example:6379")
    assert get_settings(env_file=None).redis_url == "rediss://upstash.example:6379"

    monkeypatch.setenv("KV_URL", "rediss://kv.example:6379")
    assert get_settings(env_file=None).redis_url == "rediss://kv.example:6379"

    monkeypatch.setenv("REDIS_URL", "rediss://primary.example:6379")
    assert get_settings(env_file=None).redis_url == "rediss://primary.example:6379"


def test_live_graph_uses_shared_redis_cache_and_invalidates_on_dirty(tmp_path: Path) -> None:
    """LiveGraphAggregator serves cached Redis snapshot without DB query and invalidates on notify_dirty."""

    class _FakeRedisCache:
        def __init__(self) -> None:
            self.is_redis_active = True
            self.store: dict[str, Any] = {}
            self.deleted_keys: list[str] = []
            self.set_ttls: list[int | None] = []

        def get_json(self, key: str) -> Any:
            return self.store.get(key)

        def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
            self.store[key] = value
            self.set_ttls.append(ttl_seconds)

        def delete(self, *keys: str) -> None:
            for key in keys:
                self.deleted_keys.append(key)
                self.store.pop(key, None)

    db_path = tmp_path / "live_redis.db"
    db = Database(f"sqlite:///{db_path.as_posix()}")
    db.init_schema()
    fake_cache = _FakeRedisCache()
    fake_cache.store[LIVE_GRAPH_CACHE_KEY] = {
        "generated_at": "2026-12-27T00:00:00Z",
        "summary_kpis": {"total_points_distributed": 999},
    }
    agg = LiveGraphAggregator(db=db, cache=fake_cache, debounce_seconds=60.0)
    try:
        raw = asyncio.run(agg.get_snapshot_json_bytes())
        assert json.loads(raw)["summary_kpis"]["total_points_distributed"] == 999
        assert agg.refresh_count == 0

        agg.notify_dirty({"request_id": "req_dirty"})
        assert LIVE_GRAPH_CACHE_KEY in fake_cache.deleted_keys
        assert agg.refresh_count == 1
        assert LIVE_GRAPH_CACHE_KEY in fake_cache.store
        assert fake_cache.set_ttls == [agg.redis_snapshot_ttl_seconds]
    finally:
        agg.close()
        db.close()


def test_rate_limiter_swallows_errors_and_reads_redis_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rate limiter enables swallow_errors and falls back to REDIS_URL/KV_URL/UPSTASH_REDIS_URL outside pytest."""
    assert limiter._swallow_errors is True

    monkeypatch.delenv("RATE_LIMIT_STORAGE_URI", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("KV_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_URL", raising=False)

    # Inside pytest (PYTEST_CURRENT_TEST is set), ignore REDIS_URL fallback and use memory://
    monkeypatch.setenv("REDIS_URL", "rediss://primary.example:6379")
    assert _storage_uri() == "memory://"

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert _storage_uri() == "rediss://primary.example:6379"

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("UPSTASH_REDIS_URL", "rediss://upstash.example:6379")
    assert _storage_uri() == "rediss://upstash.example:6379"

    monkeypatch.setenv("KV_URL", "rediss://kv.example:6379")
    assert _storage_uri() == "rediss://kv.example:6379"

    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "memory://explicit")
    assert _storage_uri() == "memory://explicit"


def test_password_pepper_validation_in_settings() -> None:
    """Settings allows empty PASSWORD_PEPPER, rejects weak/short values, and accepts >=32 char secrets."""
    empty_cfg = Settings(
        environment="test",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        password_pepper="",
    )
    assert empty_cfg.password_pepper == ""

    with pytest.raises(ValueError, match="PASSWORD_PEPPER"):
        Settings(
            environment="test",
            jwt_secret="j" * 48,
            qr_hmac_secret="q" * 48,
            password_pepper="short-pepper",
        )

    with pytest.raises(ValueError, match="PASSWORD_PEPPER"):
        Settings(
            environment="test",
            jwt_secret="j" * 48,
            qr_hmac_secret="q" * 48,
            password_pepper="change-me",
        )

    strong_pepper = "p" * 48
    strong_cfg = Settings(
        environment="test",
        jwt_secret="j" * 48,
        qr_hmac_secret="q" * 48,
        password_pepper=f"  {strong_pepper}  ",
    )
    assert strong_cfg.password_pepper == strong_pepper


def test_ultra_fast_peppered_argon2id_hash_verify_and_wrong_pepper_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Peppered hashes use OWASP Argon2id pep1:$argon2id$ (m=19456,t=2,p=1) and reject wrong password, wrong pepper, or unset pepper."""
    pepper = "a" * 48
    wrong_pepper = "b" * 48
    monkeypatch.setenv("PASSWORD_PEPPER", pepper)

    hashed = hash_password("CampusPass!2026")
    assert hashed.startswith("pep1:$argon2id$")
    assert "m=19456,t=2,p=1" in hashed

    assert verify_password("CampusPass!2026", hashed) is True
    assert verify_password("WrongPass!2026", hashed) is False
    assert verify_password("CampusPass!2026", hashed, pepper=wrong_pepper) is False

    monkeypatch.delenv("PASSWORD_PEPPER", raising=False)
    assert verify_password("CampusPass!2026", hashed) is False


def test_legacy_argon2_hash_transparently_upgrades_to_pep1_on_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logging in with a legacy unpeppered Argon2id hash upgrades users.password_hash to pep1:$argon2id$."""
    monkeypatch.delenv("PASSWORD_PEPPER", raising=False)
    db_path = tmp_path / "pepper_upgrade.db"
    db = Database(f"sqlite:///{db_path.as_posix()}")
    db.init_schema()
    try:
        legacy_hash = hash_password("LegacyPass123!")
        assert legacy_hash.startswith("$argon2id$")

        with db.transaction() as conn:
            col_id = conn.insert_and_get_id(
                "INSERT INTO colleges (name, code, cc_code) VALUES (?, ?, ?)",
                ("Pepper College", "PEP", "PEP-01"),
            )
            uid = conn.insert_and_get_id(
                """
                INSERT INTO users (email, password_hash, full_name, role, college_id, is_active)
                VALUES (?, ?, ?, 'student', ?, 1)
                """,
                ("legacy@pepper.edu", legacy_hash, "Legacy User", col_id),
            )

        pepper = "s" * 48
        monkeypatch.setenv("PASSWORD_PEPPER", pepper)

        assert verify_and_upgrade_user_password(db, uid, "LegacyPass123!", legacy_hash) is True
        with db.connection() as conn:
            row = conn.fetchone("SELECT password_hash FROM users WHERE id = ?", (uid,))
        assert row is not None
        upgraded_hash = str(row["password_hash"])
        assert upgraded_hash.startswith("pep1:$argon2id$")
        assert "m=19456,t=2,p=1" in upgraded_hash
        assert verify_password("LegacyPass123!", upgraded_hash) is True
        assert verify_and_upgrade_user_password(db, uid, "LegacyPass123!", upgraded_hash) is True
    finally:
        db.close()


def test_select_for_update_supports_of_clause_and_sqlite_noop() -> None:
    """select_for_update must emit `FOR UPDATE OF <table>` on Postgres and stay idempotent."""
    base = "SELECT s.id FROM sessions s LEFT JOIN colleges c ON c.id = s.id WHERE s.id = ?"
    pg_of = select_for_update(base, "postgres", of="s")
    assert pg_of.endswith("FOR UPDATE OF s")
    assert select_for_update(pg_of, "postgres", of="s") == pg_of
    assert select_for_update(base + ";", "postgres", of="s").endswith("FOR UPDATE OF s;")
    assert select_for_update(base, "postgres").endswith("FOR UPDATE")
    assert select_for_update(base, "sqlite", of="s") == base


def test_rotate_refresh_session_uses_for_update_of_s_on_postgres() -> None:
    """rotate_refresh_session must lock only `sessions s` so Postgres allows LEFT JOIN colleges."""
    captured_sql: list[str] = []

    class _FakeCursor:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            captured_sql.append(sql)

        def fetchone(self) -> None:
            return None

    class _FakeRawConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    conn = DBConnection(_FakeRawConn(), "postgres")
    cfg = Settings(environment="test", jwt_secret="j" * 48, qr_hmac_secret="q" * 48)

    with pytest.raises(HTTPException) as exc:
        rotate_refresh_session(conn, "nonexistent-refresh-token", cfg)

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "INVALID_REFRESH_TOKEN"
    assert len(captured_sql) == 1
    assert "LEFT JOIN colleges c" in captured_sql[0]
    assert captured_sql[0].rstrip().endswith("FOR UPDATE OF s")
    assert not captured_sql[0].rstrip().endswith("FOR UPDATE")
