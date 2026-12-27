"""Comprehensive automated tests for Envision competition and scoring requirements."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _login(client, email: str, password: str = "Envision@2026") -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_student_cannot_access_other_students_scores(app_client):
    client, _ = app_client
    vol_headers = _login(client, "volunteer1@envision.edu")
    # Record participation for student 2 (Diya Patel, ENV-AIT-1002)
    r = client.post(
        "/api/v1/participation",
        headers=vol_headers,
        json={
            "qr_token": "ENV-AIT-1002",
            "game_id": 1,
            "result": "winner",
            "idempotency_key": "test-other-1",
        },
    )
    assert r.status_code == 200

    # Student 1 (Aarav Sharma) logs in and checks own endpoints
    s1_headers = _login(client, "aarav@ait.edu")
    me_part = client.get("/api/v1/students/me/participation", headers=s1_headers)
    assert me_part.status_code == 200
    data = me_part.json()
    assert data["student_name"] == "Aarav Sharma"
    assert data["participations"] == []
    # Ensure no cumulative score or ranking fields exist on student dashboard response
    assert "total_points" not in data
    assert "rank" not in data
    assert "leaderboard" not in data

    # Attempting to access another student's ID via URL parameter or admin student records fails
    assert client.get("/api/v1/students/2", headers=s1_headers).status_code in (403, 404)
    assert client.get("/api/v1/admin/leaderboard/students", headers=s1_headers).status_code == 403


def test_student_cannot_access_college_leaderboard(app_client):
    client, _ = app_client
    s1_headers = _login(client, "aarav@ait.edu")
    assert client.get("/api/v1/admin/leaderboard/colleges", headers=s1_headers).status_code == 403
    assert client.get("/api/v1/admin/colleges/scores", headers=s1_headers).status_code == 403
    assert client.get("/api/v1/admin/winner", headers=s1_headers).status_code == 403
    assert client.get("/api/v1/admin/dashboard", headers=s1_headers).status_code == 403


def test_volunteer_cannot_access_admin_endpoints(app_client):
    client, _ = app_client
    vol_headers = _login(client, "volunteer1@envision.edu")
    assert client.get("/api/v1/admin/dashboard", headers=vol_headers).status_code == 403
    assert client.get("/api/v1/admin/leaderboard/colleges", headers=vol_headers).status_code == 403
    assert client.get("/api/v1/admin/leaderboard/students", headers=vol_headers).status_code == 403
    assert client.get("/api/v1/admin/winner", headers=vol_headers).status_code == 403
    assert client.get("/api/v1/admin/colleges/scores", headers=vol_headers).status_code == 403


def test_volunteer_cannot_award_points_to_unassigned_games(app_client):
    client, _ = app_client
    # volunteer1 is assigned to games 1 (Football) and 2 (Quiz Competition), NOT 3 (Code Sprint)
    vol1_headers = _login(client, "volunteer1@envision.edu")
    verify_resp = client.post(
        "/api/v1/qr/verify",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 3},
    )
    assert verify_resp.status_code == 403

    submit_resp = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={
            "qr_token": "ENV-AIT-1001",
            "game_id": 3,
            "result": "winner",
            "idempotency_key": "unassigned-game-attempt",
        },
    )
    assert submit_resp.status_code == 403


def test_admin_can_view_college_rankings_and_points_added_to_college(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")
    admin_headers = _login(client, "admin@envision.edu")

    # College A (AIT): Aarav wins Football (10) + Diya participates in Football (5) => 15
    assert client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "key-1"},
    ).status_code == 200
    assert client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1002", "game_id": 1, "result": "participant", "idempotency_key": "key-2"},
    ).status_code == 200

    # College B (BEC): Kabir participates in Quiz (5) => 5
    assert client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-BEC-2001", "game_id": 2, "result": "participant", "idempotency_key": "key-3"},
    ).status_code == 200

    lb_resp = client.get("/api/v1/admin/leaderboard/colleges", headers=admin_headers)
    assert lb_resp.status_code == 200
    colleges = lb_resp.json()["colleges"]
    assert colleges[0]["college_code"] == "AIT"
    assert colleges[0]["total_points"] == 15
    assert colleges[0]["rank"] == 1
    assert colleges[0]["total_participating_students"] == 2
    assert colleges[0]["total_game_participations"] == 2

    assert colleges[1]["college_code"] == "BEC"
    assert colleges[1]["total_points"] == 5
    assert colleges[1]["rank"] == 2


def test_duplicate_participation_does_not_award_duplicate_points(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")
    admin_headers = _login(client, "admin@envision.edu")

    first = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "dup-1"},
    )
    assert first.status_code == 200

    # Same student + same game with a different idempotency key must be rejected (409)
    second = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "dup-2"},
    )
    assert second.status_code == 409

    # Same idempotency key replays cleanly without adding points
    replay = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "dup-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True

    scores = client.get("/api/v1/admin/colleges/scores", headers=admin_headers).json()
    ait = next(c for c in scores if c["college_code"] == "AIT")
    assert ait["total_points"] == 10


def test_concurrent_submissions_cannot_produce_duplicate_scores(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")
    admin_headers = _login(client, "admin@envision.edu")

    def submit_attempt(idx: int):
        return client.post(
            "/api/v1/participation",
            headers=vol1_headers,
            json={
                "qr_token": "ENV-CRU-3001",
                "game_id": 1,
                "result": "winner",
                "idempotency_key": f"concurrent-{idx}",
            },
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(submit_attempt, range(6)))

    successes = [r for r in responses if r.status_code == 200]
    conflicts = [r for r in responses if r.status_code == 409]
    assert len(successes) == 1
    assert len(conflicts) == 5

    scores = client.get("/api/v1/admin/colleges/scores", headers=admin_headers).json()
    cru = next(c for c in scores if c["college_code"] == "CRU")
    assert cru["total_points"] == 10


def test_college_rankings_and_tie_handling(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")
    admin_headers = _login(client, "admin@envision.edu")

    # AIT gets 10 points, BEC gets 10 points -> Tie!
    assert client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "tie-1"},
    ).status_code == 200
    assert client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-BEC-2001", "game_id": 2, "result": "winner", "idempotency_key": "tie-2"},
    ).status_code == 200

    winner_resp = client.get("/api/v1/admin/winner", headers=admin_headers)
    assert winner_resp.status_code == 200
    w = winner_resp.json()
    assert w["status"] == "tie"
    assert w["is_tie"] is True
    assert w["winning_college"] is None
    assert len(w["tied_colleges"]) == 2
    assert {c["college_code"] for c in w["tied_colleges"]} == {"AIT", "BEC"}

    lb = client.get("/api/v1/admin/leaderboard/colleges", headers=admin_headers).json()["colleges"]
    assert lb[0]["rank"] == 1
    assert lb[1]["rank"] == 1
    assert lb[2]["rank"] == 3


def test_corrected_or_reversed_scores_reflected_in_college_totals(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")
    admin_headers = _login(client, "admin@envision.edu")

    sub = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "winner", "idempotency_key": "rev-1"},
    )
    assert sub.status_code == 200
    pid = sub.json()["participation_id"]

    # Prime cache
    scores1 = client.get("/api/v1/admin/colleges/scores", headers=admin_headers).json()
    assert next(c for c in scores1 if c["college_code"] == "AIT")["total_points"] == 10

    # Admin corrects winner (10) -> participant (5)
    patch1 = client.patch(
        f"/api/v1/admin/participation/{pid}",
        headers=admin_headers,
        json={"result": "participant", "notes": "Corrected to participant"},
    )
    assert patch1.status_code == 200
    assert patch1.json()["points"] == 5

    scores2 = client.get("/api/v1/admin/colleges/scores", headers=admin_headers).json()
    assert next(c for c in scores2 if c["college_code"] == "AIT")["total_points"] == 5

    # Admin reverses the record completely (is_valid = False)
    patch2 = client.patch(
        f"/api/v1/admin/participation/{pid}",
        headers=admin_headers,
        json={"is_valid": False, "notes": "Disqualified"},
    )
    assert patch2.status_code == 200
    assert patch2.json()["is_valid"] is False

    scores3 = client.get("/api/v1/admin/colleges/scores", headers=admin_headers).json()
    assert next(c for c in scores3 if c["college_code"] == "AIT")["total_points"] == 0


def test_qr_verification_workflow_and_pages(app_client):
    client, _ = app_client
    vol1_headers = _login(client, "volunteer1@envision.edu")

    # 1. Invalid QR token
    bad = client.post(
        "/api/v1/qr/verify",
        headers=vol1_headers,
        json={"qr_token": "ENV-INVALID-9999", "game_id": 1},
    )
    assert bad.status_code == 200
    assert bad.json()["valid"] is False
    assert bad.json()["eligible"] is False

    # 2. Valid eligible student
    ok = client.post(
        "/api/v1/qr/verify",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1},
    )
    assert ok.status_code == 200
    assert ok.json()["valid"] is True
    assert ok.json()["eligible"] is True
    assert ok.json()["student_name"] == "Aarav Sharma"

    # 3. Record participation and verify subsequent scan reports already_participated
    sub = client.post(
        "/api/v1/participation",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1, "result": "participant", "idempotency_key": "qr-wf-1"},
    )
    assert sub.status_code == 200

    again = client.post(
        "/api/v1/qr/verify",
        headers=vol1_headers,
        json={"qr_token": "ENV-AIT-1001", "game_id": 1},
    )
    assert again.status_code == 200
    assert again.json()["valid"] is True
    assert again.json()["eligible"] is False
    assert again.json()["already_participated"] is True

    # 4. Personal email student registration works and generates QR pass
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Priya Nair",
            "email": "priya.nair@gmail.com",
            "password": "Password123!",
            "college_id": 1,
        },
    )
    assert reg.status_code == 201
    reg_headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    qr_res = client.get("/api/v1/students/me/qr", headers=reg_headers)
    assert qr_res.status_code == 200
    assert qr_res.json()["qr_token"].startswith("ENV-AIT-")

    # 5. Frontend pages load cleanly
    for route in ("/", "/signup", "/student", "/volunteer", "/admin"):
        assert client.get(route).status_code == 200


def test_rate_limit_blocks_repeated_login_attempts(app_client):
    client, _ = app_client
    statuses = [
        client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@ait.edu", "password": "wrong-password"},
            headers={"X-Vercel-Forwarded-For": "203.0.113.10"},
        ).status_code
        for _ in range(31)
    ]
    assert statuses[:30] == [401] * 30, statuses
    assert statuses[30] == 429, statuses

    # Phone B on a different carrier IP must NOT be blocked when Phone A hits 429
    phone_b = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@ait.edu", "password": "wrong-password"},
        headers={"X-Vercel-Forwarded-For": "198.51.100.42"},
    )
    assert phone_b.status_code == 401


def test_proxy_ip_spoof_resistance_and_user_key_isolation(app_client):
    from backend.app.rate_limit import get_real_client_ip, get_rate_limit_key
    from starlette.requests import Request

    client, app = app_client

    def make_req(headers):
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {"type": "http", "app": app, "method": "POST", "path": "/api/v1/qr/verify", "headers": raw_headers, "client": ("10.0.0.5", 12345)}
        return Request(scope)

    # Spoofed leftmost XFF is ignored; rightmost public IP is selected
    assert get_real_client_ip(make_req({"X-Forwarded-For": "9.9.9.9, 49.36.128.10, 10.0.0.2"})) == "49.36.128.10"
    # Vercel edge header takes precedence over client-supplied XFF
    assert get_real_client_ip(make_req({"X-Forwarded-For": "9.9.9.9", "X-Vercel-Forwarded-For": "198.51.100.77"})) == "198.51.100.77"
    # Authenticated users on the same CGNAT IP get separate user:<id> keys
    v1_tok = _login(client, "volunteer1@envision.edu")["Authorization"].split(" ")[1]
    v2_tok = _login(client, "volunteer2@envision.edu")["Authorization"].split(" ")[1]
    k1 = get_rate_limit_key(make_req({"Authorization": f"Bearer {v1_tok}", "CF-Connecting-IP": "203.0.113.99"}))
    k2 = get_rate_limit_key(make_req({"Authorization": f"Bearer {v2_tok}", "CF-Connecting-IP": "203.0.113.99"}))
    assert k1.startswith("user:") and k2.startswith("user:") and k1 != k2


def test_health_reports_database_and_cache(app_client):
    client, _ = app_client
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database_active"] is True
    assert "redis_active" in body


def test_security_headers_present(app_client):
    client, _ = app_client
    for route in ("/", "/api/v1/health"):
        headers = client.get(route).headers
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_no_legacy_name_references_in_repo():
    root = Path(__file__).resolve().parents[2]
    legacy_spaced = "hack" + " " + "vision"
    legacy_joined = "hack" + "vision"
    for path in root.rglob("*"):
        if path.resolve() == Path(__file__).resolve():
            continue
        if path.is_file() and path.suffix in {".py", ".html", ".js", ".css", ".md", ".sql", ".yml"}:
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
            assert legacy_spaced not in text, f"Found forbidden reference in {path}"
            assert legacy_joined not in text, f"Found forbidden reference in {path}"
