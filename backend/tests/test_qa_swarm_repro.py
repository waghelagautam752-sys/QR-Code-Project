"""Regression test suite covering all confirmed QA defects fixed across Waves 1-3."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.db import (
    Database,
    DatabasePoolTimeoutError,
    _adapt_sql_placeholders,
    _map_db_exception,
)
from backend.app.main import create_app
from backend.app.rate_limit import limiter
from backend.app.security import generate_totp_code, hash_password, verify_and_consume_totp
from backend.app.seed import generate_static_qr_code, seed_defaults


def _make_app_and_client(tmp_path: Path, **setting_overrides: Any):
    limiter.reset()
    db_file = tmp_path / "qa_repro.db"
    kwargs: dict[str, Any] = {
        "environment": "test",
        "database_url": f"sqlite:///{db_file}",
        "jwt_secret": "qa-swarm-repro-jwt-secret-key-32-chars",
        "qr_hmac_secret": "qa-swarm-repro-qr-secret-key-32-chars",
        "disable_challenge_for_tests": True,
    }
    kwargs.update(setting_overrides)
    cfg = Settings(**kwargs)
    app = create_app(settings=cfg)
    return TestClient(app), app, cfg


def _login(client: TestClient, email: str, password: str = "Envision@2026") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_trusted_proxies_wildcard_fails_fast_in_production(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="trusted_proxies|TRUSTED_PROXIES|\\*"):
        Settings(
            environment="production",
            database_url=f"sqlite:///{tmp_path / 'prod.db'}",
            jwt_secret="prod-jwt-secret-key-32-characters-long",
            qr_hmac_secret="prod-qr-secret-key-32-characters-long",
            trusted_proxies=("*",),
            turnstile_secret_key="dummy-turnstile-secret",
        )


def test_adapt_sql_placeholders_skips_comments_and_dollar_quotes() -> None:
    sql = """
    -- comment with ? inside
    SELECT ? AS a, /* block ? comment */ $$dollar ? quoted$$ AS b, 'str ? lit' AS c
    WHERE x = ?
    """
    adapted = _adapt_sql_placeholders(sql, "postgres")
    assert adapted.count("%s") == 2
    assert "-- comment with ? inside" in adapted
    assert "/* block ? comment */" in adapted
    assert "$$dollar ? quoted$$" in adapted
    assert "'str ? lit'" in adapted


def test_pool_timeout_maps_to_database_pool_timeout_error() -> None:
    err = DatabasePoolTimeoutError("pool timeout after 5s")
    mapped = _map_db_exception(err, "postgres")
    assert isinstance(mapped, DatabasePoolTimeoutError)


def test_totp_single_use_replay_rejected(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'totp.db'}")
    db.init_schema()
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{tmp_path / 'totp.db'}",
        jwt_secret="qa-totp-jwt-secret-key-32-chars-long",
        qr_hmac_secret="qa-totp-qr-secret-key-32-chars-long",
        disable_challenge_for_tests=True,
    )
    seed_defaults(db, settings=cfg, seed_demo_users=True)
    with db.connection() as conn:
        admin = conn.fetchone("SELECT id FROM users WHERE email = ?", ("admin@envision.edu",))
    assert admin is not None
    secret = "JBSWY3DPEHPK3PXP"
    code = generate_totp_code(secret, for_time=1700000010)
    assert verify_and_consume_totp(db, int(admin["id"]), secret, code, for_time=1700000010) is True
    # Replaying the exact same TOTP code in the same window must fail
    assert verify_and_consume_totp(db, int(admin["id"]), secret, code, for_time=1700000015) is False
    # Next 30s time step must succeed
    next_code = generate_totp_code(secret, for_time=1700000040)
    assert verify_and_consume_totp(db, int(admin["id"]), secret, next_code, for_time=1700000040) is True
    db.close()


def test_volunteer_qr_verify_blocked_during_audit_freeze(tmp_path: Path) -> None:
    tc, _app, _cfg = _make_app_and_client(tmp_path)
    with tc as client:
        admin_h = _login(client, "admin@envision.edu")
        vol_h = _login(client, "volunteer1@envision.edu")
        stu_h = _login(client, "aarav@ait.edu")

        qr_token = client.get("/api/students/me/qr", headers=stu_h).json()["qr_token"]

        # Enable read_only_freeze via system_state key used by get_audit_mode
        with _app.state.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value_json) VALUES ('audit_mode', ?)",
                (json.dumps({"enabled": True, "read_only_freeze": True, "reason": "QA freeze test"}),),
            )

        # Volunteer QR verify must be blocked with 423
        blocked = client.post(
            "/api/volunteer/qr/verify",
            headers=vol_h,
            json={"qr_token": qr_token, "game_id": 1},
        )
        assert blocked.status_code == 423, blocked.text


def test_admin_adjust_state_machine_and_cross_admin_protection(tmp_path: Path) -> None:
    tc, app, _cfg = _make_app_and_client(tmp_path)
    with tc as client:
        admin_h = _login(client, "admin@envision.edu")
        vol_h = _login(client, "volunteer1@envision.edu")
        stu_h = _login(client, "aarav@ait.edu")

        qr_token = client.get("/api/students/me/qr", headers=stu_h).json()["qr_token"]
        sub = client.post(
            "/api/volunteer/participation",
            headers={**vol_h, "Idempotency-Key": "qa-part-1"},
            json={"qr_token": qr_token, "game_id": 1, "result": "participant"},
        )
        assert sub.status_code in (200, 201), sub.text
        sub_body = sub.json()
        part_id = sub_body.get("participation_id") or sub_body.get("id") or sub_body["participation"]["id"]

        # RESTORE on active (non-voided) record -> 409
        r_restore_active = client.post(
            f"/api/admin/participations/{part_id}/adjust",
            headers={**admin_h, "Idempotency-Key": "qa-adj-1"},
            json={"action": "RESTORE", "reason": "Cannot restore active"},
        )
        assert r_restore_active.status_code == 409, r_restore_active.text

        # REVERSE once -> 200
        r_rev1 = client.post(
            f"/api/admin/participations/{part_id}/adjust",
            headers={**admin_h, "Idempotency-Key": "qa-adj-2"},
            json={"action": "REVERSE", "reason": "First reverse"},
        )
        assert r_rev1.status_code == 200, r_rev1.text

        # REVERSE twice -> 409
        r_rev2 = client.post(
            f"/api/admin/participations/{part_id}/adjust",
            headers={**admin_h, "Idempotency-Key": "qa-adj-3"},
            json={"action": "REVERSE", "reason": "Duplicate reverse"},
        )
        assert r_rev2.status_code == 409, r_rev2.text

        # CORRECT_SCORE on voided -> 409
        r_corr_voided = client.post(
            f"/api/admin/participations/{part_id}/adjust",
            headers={**admin_h, "Idempotency-Key": "qa-adj-4"},
            json={"action": "CORRECT_SCORE", "result": "winner", "reason": "Voided record"},
        )
        assert r_corr_voided.status_code == 409, r_corr_voided.text

        # Create a second admin in DB and verify it cannot modify bootstrap admin@envision.edu
        with app.state.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO users (email, password_hash, full_name, role, is_active)
                VALUES (?, ?, ?, 'admin', 1)
                """,
                ("admin2@envision.edu", hash_password("Envision@2026"), "Second Admin"),
            )
        admin2_h = _login(client, "admin2@envision.edu")

        with app.state.db.connection() as conn:
            root_admin = conn.fetchone("SELECT id FROM users WHERE email = ?", ("admin@envision.edu",))
        assert root_admin is not None

        cross_edit = client.patch(
            f"/api/admin/users/{root_admin['id']}",
            headers=admin2_h,
            json={"is_active": False},
        )
        assert cross_edit.status_code == 403, cross_edit.text


def test_backup_omits_secrets_and_scores_only_preserves_idempotency(tmp_path: Path) -> None:
    tc, app, _cfg = _make_app_and_client(tmp_path)
    with tc as client:
        admin_h = _login(client, "admin@envision.edu")

        # Download backup and verify no raw secret fields are leaked
        dl = client.get("/api/admin/reset/backup", headers=admin_h)
        assert dl.status_code == 200, dl.text
        payload = json.loads(dl.content.decode("utf-8"))
        for user_row in payload["tables"]["users"]:
            for forbidden in ("password_hash", "totp_secret", "qr_secret", "refresh_token_hash"):
                assert forbidden not in user_row, f"Leaked {forbidden} in backup export"

        # Seed an idempotency key and execute scores_only reset -> key must survive
        with app.state.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO idempotency_keys (actor_key, endpoint, key, payload_hash, status_code, response_json, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now', '+1 day'))
                """,
                ("user:1", "POST:/api/test", "qa-survive-key", "abc", 200, "{}"),
            )

        res = client.post(
            "/api/admin/reset/execute",
            headers={**admin_h, "Idempotency-Key": "qa-reset-scores"},
            json={
                "scope": "scores_only",
                "password": "Envision@2026",
                "confirmation_phrase": "CONFIRM RESET SCORES_ONLY",
            },
        )
        assert res.status_code == 200, res.text
        with app.state.db.connection() as conn:
            row = conn.fetchone("SELECT key FROM idempotency_keys WHERE key = ?", ("qa-survive-key",))
        assert row is not None


def test_static_qr_code_64bit_entropy_and_require_otp_on_register(tmp_path: Path) -> None:
    # Newly generated static QR codes must have >= 16 hex chars (64-bit) suffix
    code = generate_static_qr_code("AIT")
    suffix = code.split("-")[-1]
    assert len(suffix) >= 16 and re.fullmatch(r"[0-9A-Fa-f]+", suffix)

    tc, _app, _cfg = _make_app_and_client(tmp_path, require_otp_on_register=True)
    with tc as client:
        # Register without OTP token when require_otp_on_register=True -> 400 OTP_REQUIRED
        reg = client.post(
            "/api/auth/register",
            json={
                "email": "nootp@ait.edu",
                "password": "Password@2026",
                "full_name": "No OTP Student",
                "college_id": 1,
                "cc_code": "AIT-CC-01",
            },
        )
        assert reg.status_code == 400, reg.text
        assert reg.json()["error"]["code"] == "OTP_REQUIRED"


def test_frontend_qa_regression_markers() -> None:
    root = Path(__file__).resolve().parents[2]
    admin_html = (root / "frontend" / "admin.html").read_text(encoding="utf-8")
    assert 'value="QR_VERIFIED"' in admin_html
    assert 'value="PARTICIPATION_RECORDED"' in admin_html
    assert 'value="QR_VERIFY"' not in admin_html

    index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    signup_html = (root / "frontend" / "signup.html").read_text(encoding="utf-8")
    for html in (index_html, signup_html):
        assert 'id="audit-mode-badge"' in html
        assert 'id="audit-freeze-banner"' in html

    qr_js = (root / "frontend" / "js" / "qr.js").read_text(encoding="utf-8")
    assert "grid[8][size - 8]" in qr_js
    assert "grid[8][size - 7]" in qr_js
