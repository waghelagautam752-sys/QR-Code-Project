"""Brick 4 Gate Tests: Rotating HMAC QR, Volunteer Ops, Idempotency, Concurrency & PII Protection."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.app.cache import CacheService
from backend.app.config import Settings
from backend.app.db import Database
from backend.app.middleware import ChallengeService, EdgeShieldMiddleware, install_error_handlers
from backend.app.rate_limit import BoundedTokenBucketShield, limiter
from backend.app.routers import auth as auth_router_module
from backend.app.routers import students as students_router_module
from backend.app.routers import volunteers as volunteers_router_module
from backend.app.security import (
    clear_session_caches,
    get_qr_bucket,
    parse_qr_token,
    sign_qr_token,
)
from backend.app.seed import seed_defaults
from backend.app.services.volunteer_service import (
    clear_live_graph_hooks,
    register_live_graph_hook,
    unregister_live_graph_hook,
)


def _build_brick4_app(
    tmp_path: Path,
    *,
    qr_rotation_seconds: int = 30,
    qr_window_buckets: int = 3,
) -> tuple[TestClient, FastAPI, Database, Settings, CacheService]:
    clear_session_caches()
    clear_live_graph_hooks()
    db_file = tmp_path / f"brick4_{time.time_ns()}.db"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_file}",
        jwt_secret="brick4-test-jwt-secret-key-at-least-32-chars",
        qr_hmac_secret="brick4-test-qr-hmac-secret-at-least-32-chars",
        qr_rotation_seconds=qr_rotation_seconds,
        qr_window_buckets=qr_window_buckets,
        disable_challenge_for_tests=True,
        otp_provider="dev",
        rate_limit_requests=1000,
    )
    db = Database(cfg.database_url)
    db.init_schema()
    seed_defaults(db, settings=cfg, seed_demo_users=True)
    cache = CacheService(redis_url="", default_ttl=60)

    app = FastAPI()
    shield = BoundedTokenBucketShield(
        max_keys=1000,
        max_target_keys=1000,
        global_requests=5000,
        general_requests=1000,
        auth_requests=100,
        auth_window_seconds=60.0,
        ban_strike_threshold=20,
    )

    app.state.settings = cfg
    app.state.db = db
    app.state.cache = cache
    app.state.shield = shield
    app.state.challenge_service = ChallengeService(settings=cfg)

    limiter.reset()
    limiter.enabled = False
    app.state.limiter = limiter
    install_error_handlers(app)

    app.include_router(auth_router_module.router)
    app.include_router(students_router_module.router)
    app.include_router(volunteers_router_module.router)

    wrapped = EdgeShieldMiddleware(app, settings=cfg, shield=shield)
    client = TestClient(wrapped, raise_server_exceptions=False)
    return client, app, db, cfg, cache


def _login(client: TestClient, email: str, password: str = "Envision@2026") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _assert_error_envelope(resp: Any, expected_status: int, expected_code: str) -> dict[str, Any]:
    assert resp.status_code == expected_status, resp.text
    body = resp.json()
    assert "error" in body, body
    err = body["error"]
    assert err["code"] == expected_code
    assert isinstance(err["message"], str) and err["message"]
    assert isinstance(err["requestId"], str) and err["requestId"]
    return body


def test_rotating_qr_issuance_and_canonical_plus_v1_student_routes(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "aarav@ait.edu")

        me_resp = client.get("/api/students/me", headers=s_headers)
        assert me_resp.status_code == 200, me_resp.text
        me_body = me_resp.json()
        assert me_body["student_name"] == "Aarav Sharma"
        assert me_body["email"] == "aarav@ait.edu"
        assert me_body["total_points"] == 0
        assert me_body["cc_code"] == "AIT-CC01"

        v1_me = client.get("/api/v1/students/me", headers=s_headers)
        assert v1_me.status_code == 200
        assert v1_me.json()["id"] == me_body["id"]

        qr_resp = client.get("/api/students/me/qr", headers=s_headers)
        assert qr_resp.status_code == 200, qr_resp.text
        qr_body = qr_resp.json()
        assert qr_body["student_name"] == "Aarav Sharma"
        assert qr_body["refresh_after_s"] == 30
        parsed = parse_qr_token(qr_body["qr_token"])
        assert parsed is not None
        assert parsed.student_id == me_body["id"]
        assert datetime.fromisoformat(qr_body["expires_at"]) > datetime.fromisoformat(qr_body["issued_at"])

        v1_qr = client.get("/api/v1/students/me/qr", headers=s_headers)
        assert v1_qr.status_code == 200
        assert parse_qr_token(v1_qr.json()["qr_token"]) is not None

        part_resp = client.get("/api/students/me/participation", headers=s_headers)
        assert part_resp.status_code == 200
        assert part_resp.json()["participations"] == []
        assert part_resp.json()["total_points"] == 0
    finally:
        db.close()


def test_student_page_uses_vendored_qr_lib_and_serves_server_time(app_client: Any) -> None:
    """Locks in offline QR display fix: /student loads vendored qrcode.min.js and /me/qr includes server_time."""
    client, _app = app_client

    lib_resp = client.get("/static/vendor/qrcode.min.js")
    assert lib_resp.status_code == 200, lib_resp.text[:300]
    assert len(lib_resp.text) > 1000
    assert "qrcode" in lib_resp.text.lower()

    page_resp = client.get("/student")
    assert page_resp.status_code == 200, page_resp.text[:300]
    assert "/static/vendor/qrcode.min.js" in page_resp.text
    assert "cdn.jsdelivr.net/npm/qrcode-generator" not in page_resp.text

    s_headers = _login(client, "aarav@ait.edu")
    qr_resp = client.get("/api/v1/students/me/qr", headers=s_headers)
    assert qr_resp.status_code == 200, qr_resp.text
    body = qr_resp.json()
    assert body["qr_token"]
    assert body["server_time"]
    assert datetime.fromisoformat(body["expires_at"]) > datetime.fromisoformat(body["issued_at"])


def test_tampered_qr_rejection_logged_in_scans_and_audit(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "aarav@ait.edu")
        v_headers = _login(client, "volunteer1@envision.edu")

        qr_token = client.get("/api/students/me/qr", headers=s_headers).json()["qr_token"]
        parts = qr_token.split(".")
        # Tamper with signature character
        bad_sig = ("A" if parts[4][0] != "A" else "B") + parts[4][1:]
        tampered_token = ".".join([*parts[:4], bad_sig])

        verify_resp = client.post(
            "/api/volunteer/qr/verify",
            headers=v_headers,
            json={"qr_token": tampered_token, "game_id": 1},
        )
        assert verify_resp.status_code == 200
        assert verify_resp.json()["valid"] is False
        assert verify_resp.json()["eligible"] is False

        submit_resp = client.post(
            "/api/volunteer/participation",
            headers={**v_headers, "Idempotency-Key": "tamper-sub-1"},
            json={"qr_token": tampered_token, "game_id": 1, "result": "winner"},
        )
        _assert_error_envelope(submit_resp, 400, "QR_INVALID_SIGNATURE")

        # Tamper with claimed student_id (attempting to impersonate another student)
        student2 = db.connection()
        with student2 as conn:
            diya = conn.fetchone("SELECT id FROM users WHERE email = ?", ("diya@ait.edu",))
        assert diya is not None
        forged_id_token = f"env2.{diya['id']}.{parts[2]}.{parts[3]}.{parts[4]}"
        forged_resp = client.post(
            "/api/volunteer/participation",
            headers={**v_headers, "Idempotency-Key": "tamper-id-1"},
            json={"qr_token": forged_id_token, "game_id": 1, "result": "winner"},
        )
        _assert_error_envelope(forged_resp, 400, "QR_INVALID_SIGNATURE")

        with db.connection() as conn:
            scans = conn.fetchall(
                "SELECT token_status, outcome, reason FROM qr_scan_events ORDER BY id ASC"
            )
            audits = conn.fetchall(
                "SELECT action, outcome, reason_code FROM audit_logs WHERE action = 'QR_REJECTED' ORDER BY id ASC"
            )
        assert len(scans) == 3
        assert all(s["outcome"] == "rejected" for s in scans)
        assert all(s["token_status"] == "invalid_signature" for s in scans)
        assert len(audits) == 3
        assert all(a["reason_code"] == "INVALID_SIGNATURE" for a in audits)
    finally:
        db.close()


def test_expired_qr_screenshot_rejection_and_clock_skew_window(tmp_path: Path) -> None:
    client, _app, db, cfg, _cache = _build_brick4_app(tmp_path)
    try:
        v_headers = _login(client, "volunteer1@envision.edu")
        with db.connection() as conn:
            student = conn.fetchone(
                "SELECT id, qr_secret FROM users WHERE email = ?", ("aarav@ait.edu",)
            )
        assert student is not None

        now_bucket = get_qr_bucket(rotation_seconds=cfg.qr_rotation_seconds)
        # +/- 1 bucket (~90s window) is valid
        prev_bucket_qr = sign_qr_token(
            int(student["id"]),
            str(student["qr_secret"]),
            bucket=now_bucket - 1,
            settings=cfg,
        )
        ok_resp = client.post(
            "/api/volunteer/qr/verify",
            headers=v_headers,
            json={"qr_token": prev_bucket_qr, "game_id": 1},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["valid"] is True
        assert ok_resp.json()["eligible"] is True

        # Expired screenshot (3 buckets = ~90+ seconds old) must be rejected
        expired_qr = sign_qr_token(
            int(student["id"]),
            str(student["qr_secret"]),
            bucket=now_bucket - 3,
            settings=cfg,
        )
        verify_exp = client.post(
            "/api/volunteer/qr/verify",
            headers=v_headers,
            json={"qr_token": expired_qr, "game_id": 1},
        )
        assert verify_exp.status_code == 200
        assert verify_exp.json()["valid"] is False
        assert verify_exp.json()["eligible"] is False

        submit_exp = client.post(
            "/api/volunteer/participation",
            headers={**v_headers, "Idempotency-Key": "expired-ss-1"},
            json={"qr_token": expired_qr, "game_id": 1, "result": "participant"},
        )
        _assert_error_envelope(submit_exp, 400, "QR_EXPIRED")

        with db.connection() as conn:
            expired_scans = conn.fetchall(
                "SELECT token_status, outcome, reason FROM qr_scan_events WHERE reason = 'expired'"
            )
            expired_audits = conn.fetchall(
                "SELECT action, reason_code FROM audit_logs WHERE action = 'QR_REJECTED' AND reason_code = 'EXPIRED'"
            )
        assert len(expired_scans) == 2
        assert len(expired_audits) == 2
    finally:
        db.close()


def test_static_qr_fallback_disabled_by_default_and_enabled_via_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        v_headers = _login(client, "volunteer1@envision.edu")

        # Default: static QR fallback is disabled
        monkeypatch.delenv("ALLOW_STATIC_QR_FALLBACK", raising=False)
        res_disabled = client.post(
            "/api/volunteer/qr/verify",
            headers=v_headers,
            json={"qr_token": "ENV-AIT-1001", "game_id": 1},
        )
        assert res_disabled.status_code == 200
        assert res_disabled.json()["valid"] is False

        sub_disabled = client.post(
            "/api/volunteer/participation",
            headers={**v_headers, "Idempotency-Key": "static-off-1"},
            json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner"},
        )
        _assert_error_envelope(sub_disabled, 400, "QR_STATIC_DISABLED")

        # Enabled via ALLOW_STATIC_QR_FALLBACK=true
        monkeypatch.setenv("ALLOW_STATIC_QR_FALLBACK", "true")
        res_enabled = client.post(
            "/api/v1/qr/verify",
            headers=v_headers,
            json={"qr_token": "ENV-AIT-1001", "game_id": 1},
        )
        assert res_enabled.status_code == 200
        assert res_enabled.json()["valid"] is True
        assert res_enabled.json()["eligible"] is True
        assert res_enabled.json()["student_name"] == "Aarav Sharma"
    finally:
        db.close()


def test_wrong_role_rejection_and_locked_volunteer_profile(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "aarav@ait.edu")
        v_headers = _login(client, "volunteer1@envision.edu")
        a_headers = _login(client, "admin@envision.edu")

        # Student & Admin cannot call volunteer routes
        for headers in (s_headers, a_headers):
            _assert_error_envelope(client.get("/api/volunteer/profile", headers=headers), 403, "FORBIDDEN")
            _assert_error_envelope(client.get("/api/volunteer/games", headers=headers), 403, "FORBIDDEN")
            _assert_error_envelope(client.get("/api/volunteer/history", headers=headers), 403, "FORBIDDEN")
            _assert_error_envelope(
                client.post(
                    "/api/volunteer/qr/verify",
                    headers=headers,
                    json={"qr_token": "env2.1.1.abcd.sig", "game_id": 1},
                ),
                403,
                "FORBIDDEN",
            )
            _assert_error_envelope(
                client.post(
                    "/api/v1/participation",
                    headers={**headers, "Idempotency-Key": "wrong-role-1"},
                    json={"qr_token": "env2.1.1.abcd.sig", "game_id": 1, "result": "winner"},
                ),
                403,
                "FORBIDDEN",
            )

        # Volunteer & Admin cannot call student routes
        for headers in (v_headers, a_headers):
            _assert_error_envelope(client.get("/api/students/me", headers=headers), 403, "FORBIDDEN")
            _assert_error_envelope(client.get("/api/students/me/qr", headers=headers), 403, "FORBIDDEN")
            _assert_error_envelope(client.get("/api/students/me/participation", headers=headers), 403, "FORBIDDEN")

        # Volunteer profile is read-only locked
        prof = client.get("/api/volunteer/profile", headers=v_headers)
        assert prof.status_code == 200
        assert prof.json()["locked"] is True
        assert len(prof.json()["assigned_games"]) == 2

        _assert_error_envelope(
            client.put("/api/volunteer/profile", headers=v_headers, json={"full_name": "Hacked"}),
            403,
            "VOLUNTEER_PROFILE_LOCKED",
        )
        _assert_error_envelope(
            client.patch("/api/v1/volunteer/profile", headers=v_headers, json={"full_name": "Hacked"}),
            403,
            "VOLUNTEER_PROFILE_LOCKED",
        )
    finally:
        db.close()


def test_unassigned_game_rejection(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "aarav@ait.edu")
        v1_headers = _login(client, "volunteer1@envision.edu")
        qr_token = client.get("/api/students/me/qr", headers=s_headers).json()["qr_token"]

        # volunteer1 is assigned to games 1 & 2, NOT game 3 (Quiz Bowl)
        v_resp = client.post(
            "/api/volunteer/qr/verify",
            headers=v1_headers,
            json={"qr_token": qr_token, "game_id": 3},
        )
        _assert_error_envelope(v_resp, 403, "UNASSIGNED_GAME")

        s_resp = client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "unassigned-1"},
            json={"qr_token": qr_token, "game_id": 3, "result": "winner"},
        )
        _assert_error_envelope(s_resp, 403, "UNASSIGNED_GAME")

        # Game 999 does not exist -> 404
        missing_resp = client.post(
            "/api/volunteer/qr/verify",
            headers=v1_headers,
            json={"qr_token": qr_token, "game_id": 999},
        )
        _assert_error_envelope(missing_resp, 404, "GAME_NOT_FOUND")
    finally:
        db.close()


def test_payload_bound_idempotency_replay_vs_409_conflict(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "aarav@ait.edu")
        v1_headers = _login(client, "volunteer1@envision.edu")
        qr_token = client.get("/api/students/me/qr", headers=s_headers).json()["qr_token"]

        hook_events: list[dict[str, Any]] = []
        register_live_graph_hook(hook_events.append)
        try:
            # First submission commits and triggers live_graph hook
            first = client.post(
                "/api/volunteer/participation",
                headers={**v1_headers, "Idempotency-Key": "idem-payload-1"},
                json={"qr_token": qr_token, "game_id": 1, "result": "winner", "notes": "round 1"},
            )
            assert first.status_code == 200, first.text
            first_body = first.json()
            assert first_body["idempotent_replay"] is False
            assert first_body["points_awarded"] == 10
            assert first_body["result"] == "winner"
            assert len(hook_events) == 1

            # Exact same key + same payload replays cleanly with idempotent_replay=True and does NOT re-fire hook
            replay = client.post(
                "/api/v1/participation",
                headers={**v1_headers, "Idempotency-Key": "idem-payload-1"},
                json={"qr_token": qr_token, "game_id": 1, "result": "winner", "notes": "round 1"},
            )
            assert replay.status_code == 200, replay.text
            replay_body = replay.json()
            assert replay_body["idempotent_replay"] is True
            assert replay_body["participation_id"] == first_body["participation_id"]
            assert replay_body["points_awarded"] == 10
            assert len(hook_events) == 1

            # Same key + DIFFERENT payload (result changed to participant) -> 409 IDEMPOTENCY_CONFLICT
            conflict = client.post(
                "/api/volunteer/participation",
                headers={**v1_headers, "Idempotency-Key": "idem-payload-1"},
                json={"qr_token": qr_token, "game_id": 1, "result": "participant", "notes": "round 1"},
            )
            _assert_error_envelope(conflict, 409, "IDEMPOTENCY_CONFLICT")
        finally:
            unregister_live_graph_hook(hook_events.append)

        # Verify student has only 1 active participation and 10 total points
        me_part = client.get("/api/students/me/participation", headers=s_headers)
        assert me_part.status_code == 200
        assert me_part.json()["total_points"] == 10
        assert len(me_part.json()["participations"]) == 1
    finally:
        db.close()


def test_concurrent_double_award_prevention(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "vikram@cru.edu")
        v1_headers = _login(client, "volunteer1@envision.edu")
        qr_token = client.get("/api/students/me/qr", headers=s_headers).json()["qr_token"]

        def _submit(idx: int) -> Any:
            return client.post(
                "/api/volunteer/participation",
                headers={**v1_headers, "Idempotency-Key": f"conc-award-{idx}"},
                json={"qr_token": qr_token, "game_id": 1, "result": "winner"},
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(_submit, range(8)))

        successes = [r for r in responses if r.status_code == 200]
        conflicts = [r for r in responses if r.status_code == 409]
        assert len(successes) == 1, [r.text for r in responses]
        assert len(conflicts) == 7

        me_part = client.get("/api/students/me/participation", headers=s_headers)
        assert me_part.status_code == 200
        assert me_part.json()["total_points"] == 10
        assert len(me_part.json()["participations"]) == 1
    finally:
        db.close()


def test_re_participation_after_void_and_audit_mode_freeze(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s_headers = _login(client, "diya@ait.edu")
        v1_headers = _login(client, "volunteer1@envision.edu")
        qr_token = client.get("/api/students/me/qr", headers=s_headers).json()["qr_token"]

        # 1. Initial participation recorded as participant (+5)
        first = client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "void-step-1"},
            json={"qr_token": qr_token, "game_id": 1, "result": "participant"},
        )
        assert first.status_code == 200
        first_pid = first.json()["participation_id"]

        # While valid, verify reports already_participated=True, eligible=False
        v_check1 = client.post(
            "/api/volunteer/qr/verify",
            headers=v1_headers,
            json={"qr_token": qr_token, "game_id": 1},
        )
        assert v_check1.status_code == 200
        assert v_check1.json()["eligible"] is False
        assert v_check1.json()["already_participated"] is True
        assert v_check1.json()["existing_result"] == "participant"

        # 2. Void the record (is_valid = 0)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE participations SET is_valid = 0, voided_at = datetime('now') WHERE id = ?",
                (first_pid,),
            )

        # Now verify reports eligible=True, already_participated=False
        v_check2 = client.post(
            "/api/volunteer/qr/verify",
            headers=v1_headers,
            json={"qr_token": qr_token, "game_id": 1},
        )
        assert v_check2.status_code == 200
        assert v_check2.json()["valid"] is True
        assert v_check2.json()["eligible"] is True
        assert v_check2.json()["already_participated"] is False

        # 3. Re-participation succeeds cleanly and awards new points (+10)
        second = client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "void-step-2"},
            json={"qr_token": qr_token, "game_id": 1, "result": "winner"},
        )
        assert second.status_code == 200, second.text
        second_pid = second.json()["participation_id"]
        assert second_pid != first_pid
        assert second.json()["points_awarded"] == 10

        me_part = client.get("/api/students/me/participation", headers=s_headers)
        assert me_part.status_code == 200
        assert me_part.json()["total_points"] == 10
        assert len(me_part.json()["participations"]) == 1
        assert me_part.json()["participations"][0]["result"] == "winner"

        # 4. Enable AUDIT_MODE read_only_freeze -> volunteer mutation returns 423 AUDIT_MODE_ACTIVE
        with db.transaction() as conn:
            conn.execute(
                "UPDATE system_state SET value_json = ? WHERE key = 'audit_mode'",
                (json.dumps({"enabled": True, "read_only_freeze": True}),),
            )
        frozen_resp = client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "frozen-step-3"},
            json={"qr_token": qr_token, "game_id": 2, "result": "winner"},
        )
        _assert_error_envelope(frozen_resp, 423, "AUDIT_MODE_ACTIVE")
    finally:
        db.close()


def test_volunteer_history_hides_student_email_and_college_pii(tmp_path: Path) -> None:
    client, _app, db, _cfg, _cache = _build_brick4_app(tmp_path)
    try:
        s1_headers = _login(client, "aarav@ait.edu")
        s2_headers = _login(client, "kabir@bec.edu")
        v1_headers = _login(client, "volunteer1@envision.edu")

        qr1 = client.get("/api/students/me/qr", headers=s1_headers).json()["qr_token"]
        qr2 = client.get("/api/students/me/qr", headers=s2_headers).json()["qr_token"]

        assert client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "hist-1"},
            json={"qr_token": qr1, "game_id": 1, "result": "winner", "notes": "sensitive-note"},
        ).status_code == 200
        assert client.post(
            "/api/volunteer/participation",
            headers={**v1_headers, "Idempotency-Key": "hist-2"},
            json={"qr_token": qr2, "game_id": 2, "result": "participant"},
        ).status_code == 200

        hist_resp = client.get("/api/volunteer/history", headers=v1_headers)
        assert hist_resp.status_code == 200, hist_resp.text
        body = hist_resp.json()
        assert len(body["items"]) == 2

        expected_keys = {
            "participation_id",
            "student_name",
            "game_name",
            "result",
            "points_awarded",
            "is_valid",
            "created_at",
        }
        raw_text = hist_resp.text.lower()
        assert "aarav@ait.edu" not in raw_text
        assert "kabir@bec.edu" not in raw_text
        assert "apex institute" not in raw_text
        assert "beacon engineering" not in raw_text
        assert "sensitive-note" not in raw_text

        for item in body["items"]:
            assert set(item.keys()) == expected_keys
            assert item["is_valid"] is True

        # Legacy /api/v1/volunteer/history alias returns identical privacy-safe schema
        v1_hist = client.get("/api/v1/volunteer/history", headers=v1_headers)
        assert v1_hist.status_code == 200
        assert v1_hist.json() == body
    finally:
        db.close()
