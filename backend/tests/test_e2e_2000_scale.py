"""Brick 8 Gate: 2,000-Attendee E2E Simulator, Flood Resilience, 200-SSE Fanout & Scoped Reset."""

from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any, Iterator, Optional

from fastapi.testclient import TestClient
import httpx
import pytest

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.rate_limit import BoundedTokenBucketShield
from backend.app.security import (
    clear_session_caches,
    generate_totp_code,
    hash_password,
    sign_qr_token,
)
from backend.app.seed import generate_qr_secret, generate_static_qr_code

ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT_DIR / "frontend"


def _login(
    client: TestClient,
    email: str,
    password: str = "Envision@2026",
    totp_code: Optional[str] = None,
) -> dict[str, str]:
    payload: dict[str, Any] = {"email": email, "password": password}
    if totp_code is not None:
        payload["totp_code"] = totp_code
    resp = client.post("/api/auth/login", json=payload)
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _assert_error(resp: Any, expected_status: int, expected_code: str) -> dict[str, Any]:
    assert resp.status_code == expected_status, resp.text
    body = resp.json()
    assert "error" in body, body
    assert body["error"]["code"] == expected_code
    assert body["error"]["message"]
    assert body["error"]["requestId"]
    return body


@contextmanager
def _null_log_sink() -> Iterator[None]:
    """Keep JSON log serialization active while avoiding console stderr I/O bottlenecks."""
    env_logger = logging.getLogger("envision")
    prev_handlers = list(env_logger.handlers)
    prev_propagate = env_logger.propagate
    env_logger.handlers = [logging.NullHandler()]
    env_logger.propagate = False
    try:
        yield
    finally:
        env_logger.handlers = prev_handlers
        env_logger.propagate = prev_propagate


class _ASGIStreamResponse:
    """Chunked ASGI streaming response reader for bounded non-hanging SSE tests."""

    def __init__(
        self,
        status_code: int,
        headers: dict[str, str],
        body_queue: asyncio.Queue[Optional[bytes]],
    ) -> None:
        self.status_code = status_code
        self.headers = headers
        self._body_queue = body_queue

    async def aiter_lines(self):
        buf = ""
        while True:
            chunk = await self._body_queue.get()
            if chunk is None:
                if buf:
                    yield buf
                break
            buf += chunk.decode("utf-8")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                yield line


@asynccontextmanager
async def _open_sse_stream(
    asgi_app: Any,
    url_path: str,
    headers: Optional[dict[str, str]] = None,
):
    """Open a bounded ASGI SSE stream and guarantee clean disconnect on exit."""
    path, _, query = url_path.partition("?")
    raw_headers = [
        (b"host", b"testserver"),
        (b"accept", b"text/event-stream"),
    ]
    if headers:
        for k, v in headers.items():
            raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query.encode("latin-1"),
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 51000),
        "server": ("testserver", 80),
    }

    req_sent = False
    disconnect_event = asyncio.Event()
    started_event = asyncio.Event()
    body_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
    status_code = 500
    resp_headers: dict[str, str] = {}

    async def receive() -> dict[str, Any]:
        nonlocal req_sent
        if not req_sent:
            req_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, resp_headers
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            status_code = int(message["status"])
            resp_headers = {
                bytes(k).decode("latin-1").lower(): bytes(v).decode("latin-1")
                for k, v in (message.get("headers") or ())
            }
            started_event.set()
        elif msg_type == "http.response.body":
            body = message.get("body", b"")
            if body:
                await body_queue.put(body)
            if not message.get("more_body", False):
                await body_queue.put(None)

    app_task = asyncio.create_task(asgi_app(scope, receive, send))
    try:
        await asyncio.wait_for(started_event.wait(), timeout=5.0)
        yield _ASGIStreamResponse(status_code, resp_headers, body_queue)
    finally:
        disconnect_event.set()
        try:
            await asyncio.wait_for(app_task, timeout=2.0)
        except asyncio.TimeoutError:
            app_task.cancel()
            try:
                await app_task
            except asyncio.CancelledError:
                pass


async def _read_next_sse_event(line_iter: Any, *, timeout: float = 5.0) -> dict[str, str]:
    event_data: dict[str, str] = {}
    data_lines: list[str] = []

    async def _consume() -> dict[str, str]:
        async for raw_line in line_iter:
            line = raw_line.rstrip("\r\n")
            if line == "":
                if event_data or data_lines:
                    if data_lines:
                        event_data["data"] = "\n".join(data_lines)
                    return event_data
                continue
            if line.startswith(":"):
                continue
            if ":" in line:
                field, val = line.split(":", 1)
                val = val.lstrip(" ")
                if field == "data":
                    data_lines.append(val)
                else:
                    event_data[field] = val
        raise EOFError("SSE stream closed before completing an event")

    return await asyncio.wait_for(_consume(), timeout=timeout)


def _build_e2e_app(
    tmp_path: Path,
    *,
    enable_rate_limit: bool = False,
    rate_limit_requests: int = 5000,
) -> tuple[Any, Path, Settings]:
    clear_session_caches()
    db_file = tmp_path / f"e2e_2000_{time.time_ns()}.db"
    backup_dir = tmp_path / "backups"
    cfg = Settings(
        environment="test",
        database_url=f"sqlite:///{db_file}",
        jwt_secret="e2e-2000-test-jwt-secret-key-min-32-chars",
        qr_hmac_secret="e2e-2000-test-qr-hmac-secret-min-32-chars",
        disable_challenge_for_tests=True,
        otp_provider="dev",
        rate_limit_requests=rate_limit_requests,
    )
    app = create_app(
        settings=cfg,
        seed_on_startup=True,
        enable_rate_limit=enable_rate_limit,
    )
    app.state.backup_dir = backup_dir
    return app, backup_dir, cfg


def _seed_synthetic_students(
    app: Any,
    cfg: Settings,
    *,
    count: int,
    college_ids: list[int],
) -> list[dict[str, Any]]:
    """Seed `count` synthetic students in a single fast SQLite WAL transaction."""
    db = app.state.db
    shared_pw_hash = hash_password("Student@2026")
    rows: list[tuple[Any, ...]] = []
    meta: list[dict[str, Any]] = []

    for idx in range(count):
        cid = college_ids[idx % len(college_ids)]
        email = f"sim.student.{idx:04d}@simcollege{(idx % len(college_ids)) + 1}.edu"
        full_name = f"Simulated Student {idx:04d}"
        qr_sec = generate_qr_secret()
        static_qr = f"ENV-SIM-{idx:04d}-{secrets.token_hex(2).upper()}"
        rows.append((email, full_name, shared_pw_hash, "student", cid, None, None, qr_sec, static_qr, 1))
        meta.append({"email": email, "full_name": full_name, "college_id": cid, "qr_secret": qr_sec})

    with db.transaction() as conn:
        for row in rows:
            conn.execute(
                """
                INSERT INTO users (
                    email, full_name, password_hash, role, college_id,
                    custom_college_name, custom_cc_name, qr_secret, static_qr_code, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        inserted = conn.fetchall(
            "SELECT id, email, college_id, qr_secret FROM users WHERE email LIKE 'sim.student.%' ORDER BY id ASC"
        )

    return [
        {
            "id": int(r["id"]),
            "email": str(r["email"]),
            "college_id": int(r["college_id"]),
            "qr_secret": str(r["qr_secret"]),
        }
        for r in inserted
    ]


def test_frontend_html_routes_and_js_module_resolution(tmp_path: Path) -> None:
    """All 7 HTML pages return 200 and every ES module import & DOM hook resolves cleanly."""
    app, _backup_dir, _cfg = _build_e2e_app(tmp_path, enable_rate_limit=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        for route in ("/", "/home", "/signup", "/student", "/volunteer", "/admin", "/reset"):
            resp = client.get(route)
            assert resp.status_code == 200, f"Expected 200 on {route}, got {resp.status_code}"
            assert "text/html" in resp.headers.get("content-type", "")
            for script_src in re.findall(r'<script[^>]+src="(/static/[^"]+)"', resp.text):
                asset = client.get(script_src)
                assert asset.status_code == 200, f"Missing JS asset {script_src} from {route}"

    js_dir = FRONTEND_DIR / "js"
    exports_by_file: dict[str, set[str]] = {}
    for js_file in js_dir.glob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        exports_by_file[js_file.name] = set(
            re.findall(
                r"export\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z0-9_]+)",
                src,
            )
        )

    for js_file in js_dir.glob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        for match in re.finditer(r'import\s*\{([^}]+)\}\s*from\s*["\']\./([^"\']+)["\']', src):
            imported_symbols = [
                part.strip().split(" as ")[0].strip()
                for part in match.group(1).split(",")
                if part.strip()
            ]
            target_file = match.group(2)
            assert target_file in exports_by_file, f"{js_file.name} imports missing file ./{target_file}"
            missing = [sym for sym in imported_symbols if sym not in exports_by_file[target_file]]
            assert not missing, f"{js_file.name} imports missing symbols {missing} from ./{target_file}"

    # Verify strict HTML <-> JS ID parity for all shell-backed pages
    strict_pairs = [
        ("home.html", "js/home.js"),
        ("student.html", "js/student.js"),
        ("volunteer.html", "js/volunteer.js"),
        ("admin.html", "js/admin.js"),
        ("reset.html", "js/reset.js"),
    ]
    for html_name, js_rel in strict_pairs:
        html_ids = set(re.findall(r'id=["\']([^"\']+)["\']', (FRONTEND_DIR / html_name).read_text(encoding="utf-8")))
        js_ids = set(re.findall(r'getElementById\(["\']([^"\']+)["\']\)', (FRONTEND_DIR / js_rel).read_text(encoding="utf-8")))
        missing_ids = sorted(js_ids - html_ids)
        assert not missing_ids, f"{html_name} missing IDs required by {js_rel}: {missing_ids}"


def test_e2e_2000_attendees_lifecycle_audit_mode_and_scoped_reset(tmp_path: Path) -> None:
    """Full 2,000+ attendee E2E lifecycle: CSV + Other college, concurrent scans, adjustments, freeze & reset."""
    app, backup_dir, cfg = _build_e2e_app(tmp_path, enable_rate_limit=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        admin_headers = _login(client, "admin@envision.edu")
        vol1_headers = _login(client, "volunteer1@envision.edu")
        vol2_headers = _login(client, "volunteer2@envision.edu")

        # 1. Bulk CSV import (canonical colleges + custom "Other" college)
        csv_lines = ["full_name,email,password,role,college_code,college_name,cc_code"]
        codes = ["AIT", "BEC", "CRU"]
        for i in range(30):
            if i < 24:
                code = codes[i % 3]
                csv_lines.append(
                    f"CSV Student {i:02d},csv.stud.{i:02d}@college.edu,Student@2026,student,{code},,{code}-CC01"
                )
            else:
                csv_lines.append(
                    f"CSV Other {i:02d},csv.other.{i:02d}@other.edu,Student@2026,student,,Horizon Polytech,HOR-CC01"
                )

        csv_resp = client.post(
            "/api/admin/users/import-csv",
            headers={**admin_headers, "Idempotency-Key": "e2e-csv-2000"},
            json={"csv": "\n".join(csv_lines)},
        )
        assert csv_resp.status_code == 200, csv_resp.text
        csv_report = csv_resp.json()
        assert csv_report["total_rows"] == 30
        assert csv_report["created_count"] == 30
        assert csv_report["error_count"] == 0

        # 2. Public student registration using "Other" custom college & CC Name
        other_reg = client.post(
            "/api/auth/register",
            json={
                "full_name": "Meera Kulkarni",
                "email": "meera.k@zenith.edu",
                "password": "Password123!",
                "custom_college_name": "Nova Engineering Institute",
                "custom_cc_name": "NOV-CC01",
            },
        )
        assert other_reg.status_code == 201, other_reg.text
        other_user = other_reg.json()["user"]
        assert other_user["college_name"] == "Nova Engineering Institute"

        # 3. Seed remaining synthetic attendees to surpass 2,000 students total
        colleges = client.get("/api/admin/colleges", headers=admin_headers).json()
        college_ids = [int(c["id"]) for c in colleges]
        assert len(college_ids) >= 5  # 3 canonical + Horizon Polytech + Nova Engineering Institute
        seeded_students = _seed_synthetic_students(app, cfg, count=1970, college_ids=college_ids)
        assert len(seeded_students) == 1970

        dash_initial = client.get("/api/admin/dashboard", headers=admin_headers).json()
        assert dash_initial["total_registered_students"] >= 2005
        assert dash_initial["total_participating_colleges"] >= 5

        # 4. Concurrent volunteer QR scans & score submissions across games 1, 2 (vol1) and 3, 4 (vol2)
        sample_cohort = seeded_students[:60]

        def _scan_and_score(idx: int) -> tuple[int, int, str]:
            stud = sample_cohort[idx]
            qr_tok = sign_qr_token(stud["id"], stud["qr_secret"], settings=cfg)
            if idx % 2 == 0:
                hdrs = vol1_headers
                game_id = 1 if (idx % 4 == 0) else 2
            else:
                hdrs = vol2_headers
                game_id = 3 if (idx % 4 == 1) else 4

            v_resp = client.post(
                "/api/volunteer/qr/verify",
                headers=hdrs,
                json={"qr_token": qr_tok, "game_id": game_id},
            )
            assert v_resp.status_code == 200, v_resp.text
            assert v_resp.json()["eligible"] is True

            result = "winner" if idx % 3 == 0 else "participant"
            s_resp = client.post(
                "/api/volunteer/participation",
                headers={**hdrs, "Idempotency-Key": f"e2e-sub-{idx}"},
                json={"qr_token": qr_tok, "game_id": game_id, "result": result, "notes": f"match-{idx}"},
            )
            assert s_resp.status_code == 200, s_resp.text
            return int(s_resp.json()["participation_id"]), game_id, result

        with ThreadPoolExecutor(max_workers=8) as pool:
            submitted = list(pool.map(_scan_and_score, range(len(sample_cohort))))

        assert len(submitted) == 60

        # Verify volunteer history hides PII (no email or college_name fields)
        vol_hist = client.get("/api/volunteer/history", headers=vol1_headers).json()
        assert len(vol_hist["items"]) >= 30
        for item in vol_hist["items"]:
            assert "student_email" not in item
            assert "email" not in item
            assert "college_name" not in item

        # 5. Admin VERIFY / CORRECT_SCORE / REVERSE on recorded participations
        p_verify_id, _, _ = submitted[0]
        p_correct_id, _, _ = submitted[1]
        p_reverse_id, _, _ = submitted[2]

        r_verify = client.post(
            f"/api/admin/participations/{p_verify_id}/adjust",
            headers={**admin_headers, "Idempotency-Key": "e2e-adj-verify"},
            json={"action": "VERIFY", "reason": "Verified booth sheet"},
        )
        assert r_verify.status_code == 200, r_verify.text
        assert r_verify.json()["adjustment_count"] == 1

        new_correct_result = "participant" if submitted[1][2] == "winner" else "winner"
        r_correct = client.post(
            f"/api/admin/participations/{p_correct_id}/adjust",
            headers={**admin_headers, "Idempotency-Key": "e2e-adj-correct"},
            json={"action": "CORRECT_SCORE", "result": new_correct_result, "reason": "Scorecard correction"},
        )
        assert r_correct.status_code == 200, r_correct.text
        assert r_correct.json()["result"] == new_correct_result

        r_reverse = client.post(
            f"/api/admin/participations/{p_reverse_id}/adjust",
            headers={**admin_headers, "Idempotency-Key": "e2e-adj-reverse"},
            json={"action": "REVERSE", "reason": "Disqualified entry"},
        )
        assert r_reverse.status_code == 200, r_reverse.text
        assert r_reverse.json()["is_valid"] is False

        # 6. AUDIT_MODE freeze enforcement (423 LOCKED for non-admin mutations)
        freeze_on = client.post(
            "/api/admin/system/audit-mode",
            headers=admin_headers,
            json={"enabled": True, "read_only_freeze": True},
        )
        assert freeze_on.status_code == 200, freeze_on.text
        assert freeze_on.json()["read_only_freeze"] is True

        frozen_stud = seeded_students[100]
        frozen_qr = sign_qr_token(frozen_stud["id"], frozen_stud["qr_secret"], settings=cfg)
        blocked_vol = client.post(
            "/api/volunteer/participation",
            headers={**vol1_headers, "Idempotency-Key": "e2e-frozen-vol"},
            json={"qr_token": frozen_qr, "game_id": 1, "result": "participant"},
        )
        _assert_error(blocked_vol, 423, "AUDIT_MODE_ACTIVE")

        blocked_reg = client.post(
            "/api/auth/register",
            json={
                "full_name": "Blocked Registrant",
                "email": "blocked.freeze@ait.edu",
                "password": "Password123!",
                "college_id": 1,
            },
        )
        _assert_error(blocked_reg, 423, "AUDIT_MODE_ACTIVE")

        freeze_off = client.post(
            "/api/admin/system/audit-mode",
            headers=admin_headers,
            json={"enabled": False, "read_only_freeze": False},
        )
        assert freeze_off.status_code == 200
        assert freeze_off.json()["read_only_freeze"] is False

        # 7. Pre-reset backup + Admin TOTP + Scoped Reset (`users_only`) + surviving SYSTEM_RESET audit
        totp_secret = client.get("/api/admin/totp/setup", headers=admin_headers).json()["secret"]
        assert (
            client.post(
                "/api/admin/totp/confirm",
                headers=admin_headers,
                json={"code": generate_totp_code(totp_secret)},
            ).status_code
            == 200
        )

        dl_backup = client.get("/api/admin/reset/backup", headers=admin_headers)
        assert dl_backup.status_code == 200, dl_backup.text
        assert dl_backup.headers["x-backup-sha256"] == hashlib.sha256(dl_backup.content).hexdigest()
        dl_doc = json.loads(dl_backup.content.decode("utf-8"))
        assert len(dl_doc["tables"]["users"]) >= 2008
        assert len(dl_doc["tables"]["participations"]) == 60

        reset_resp = client.post(
            "/api/admin/reset/execute",
            headers={**admin_headers, "Idempotency-Key": "e2e-reset-users-only"},
            json={
                "scope": "users_only",
                "password": "Envision@2026",
                "totp_code": generate_totp_code(totp_secret),
                "confirmation_phrase": "CONFIRM RESET USERS_ONLY",
            },
        )
        assert reset_resp.status_code == 200, reset_resp.text
        reset_body = reset_resp.json()
        assert reset_body["executed"] is True
        assert reset_body["deleted_counts"]["users"] >= 2007
        assert reset_body["deleted_counts"]["participations"] == 60
        assert (backup_dir / reset_body["backup_filename"]).is_file()

        # Root Admin + SYSTEM_RESET audit record survive reset (next TOTP step t+30s, anti-replay safe)
        fresh_admin = _login(
            client,
            "admin@envision.edu",
            totp_code=generate_totp_code(totp_secret, for_time=time.time() + 30),
        )
        ov_after = client.get("/api/admin/reset/overview", headers=fresh_admin).json()
        assert ov_after["counts"]["students"] == 0
        assert ov_after["counts"]["participations"] == 0

        audits = client.get("/api/admin/audit-logs?action=SYSTEM_RESET", headers=fresh_admin).json()
        assert len(audits["items"]) >= 1
        assert audits["items"][0]["details"]["scope"] == "users_only"
        assert audits["items"][0]["details"]["backup_sha256"] == reset_body["backup_sha256"]


def test_e2e_1000rps_otp_flood_and_legit_responsiveness(tmp_path: Path) -> None:
    """1,000+ req/s flood hitting `/api/auth/request-otp` absorbs abuse with 429 while legit traffic stays fast."""
    async def _run() -> dict[str, Any]:
        app, _backup_dir, cfg = _build_e2e_app(tmp_path, enable_rate_limit=True, rate_limit_requests=120)
        shield = BoundedTokenBucketShield(
            max_keys=5000,
            max_target_keys=2500,
            global_requests=600,
            global_window_seconds=10.0,
            general_requests=120,
            general_window_seconds=10.0,
            auth_requests=5,
            auth_window_seconds=60.0,
            ban_strike_threshold=5,
            ban_strike_window_seconds=10.0,
            ban_ttl_seconds=60.0,
        )
        app.state.shield = shield
        # Disable inner SlowAPI limiter middleware for the raw flood loop so EdgeShield absorbs at >1,000 req/s
        app.state.limiter.enabled = False

        async with app.router.lifespan_context(app):
            # Re-bind our deterministic shield after lifespan setup
            app.state.shield = shield
            attacker_ips = [f"203.0.113.{10 + idx}" for idx in range(6)]
            attacker_clients = [
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=(ip, 41000 + idx)),
                    base_url="http://e2e.local",
                )
                for idx, ip in enumerate(attacker_ips)
            ]
            legit_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("198.51.100.42", 52000)),
                base_url="http://e2e.local",
            )

            total_requests = 1200
            try:
                # Warm up legit route
                warm = await legit_client.get("/api/health")
                assert warm.status_code == 200

                async def _attack(idx: int) -> tuple[int, dict[str, Any], str]:
                    c = attacker_clients[idx % len(attacker_clients)]
                    resp = await c.post(
                        "/api/auth/request-otp",
                        json={
                            "target": f"floodbot{idx}@spam.test",
                            "channel": "dev",
                            "purpose": "register",
                        },
                        headers={
                            "X-Forwarded-For": f"198.18.{(idx >> 8) & 255}.{idx & 255}",
                            "X-Request-Id": "e2e_flood_1000",
                        },
                    )
                    return resp.status_code, resp.json(), resp.headers.get("retry-after", "")

                with _null_log_sink():
                    started = time.perf_counter()
                    results = await asyncio.gather(*(_attack(i) for i in range(total_requests)))
                    elapsed_s = time.perf_counter() - started

                counts = Counter(code for code, _, _ in results)
                rps = total_requests / max(elapsed_s, 1e-6)
                assert sum(c for s, c in counts.items() if s >= 500) == 0, counts
                assert rps >= 1000.0, f"Expected >= 1,000 req/s, got {rps:.1f} req/s ({elapsed_s:.3f}s)"
                assert counts[429] >= 1100, f"Expected >= 1100 429s, got {counts}"

                sample_429 = next((body, ra) for code, body, ra in results if code == 429)
                assert sample_429[0]["error"]["code"] == "RATE_LIMITED"
                assert sample_429[0]["error"]["requestId"] == "e2e_flood_1000"
                assert int(sample_429[1]) >= 1

                stats = shield.stats()
                assert stats["buckets"] <= stats["max_keys"]
                assert stats["banned_ips"] <= stats["max_keys"]

                # Legitimate user remains fast & unblocked during/immediately after the flood
                legit_t0 = time.perf_counter()
                h_resp = await legit_client.get("/api/health")
                otp_resp = await legit_client.post(
                    "/api/auth/request-otp",
                    json={"target": "legit.student@ait.edu", "channel": "dev", "purpose": "register"},
                )
                legit_ms = (time.perf_counter() - legit_t0) * 1000.0

                assert h_resp.status_code == 200
                assert otp_resp.status_code == 202, otp_resp.text
                assert legit_ms < 250.0, f"Legitimate latency {legit_ms:.2f}ms exceeded 250ms"

                return {"rps": round(rps, 1), "elapsed_s": round(elapsed_s, 4), "counts": dict(counts), "legit_ms": round(legit_ms, 2)}
            finally:
                await asyncio.gather(*(c.aclose() for c in attacker_clients), legit_client.aclose())

    metrics = asyncio.run(_run())
    assert metrics["rps"] >= 1000.0


def test_e2e_200_concurrent_sse_listeners_on_2000_student_db(tmp_path: Path) -> None:
    """200 concurrent SSE listeners on `/api/live/graph-stream` receive live updates without hanging."""
    async def _run() -> None:
        app, _backup_dir, cfg = _build_e2e_app(tmp_path, enable_rate_limit=False)
        async with app.router.lifespan_context(app):
            # Speed up debounce slightly for fast bounded test while preserving 200-client fanout path
            aggregator = app.state.live_graph
            aggregator.debounce_seconds = 0.02

            colleges = app.state.db.connection()
            with colleges as conn:
                c_rows = conn.fetchall("SELECT id FROM colleges ORDER BY id ASC")
            seeded = _seed_synthetic_students(app, cfg, count=2000, college_ids=[int(r["id"]) for r in c_rows])
            assert len(seeded) == 2000

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://e2e.local",
                timeout=10.0,
            ) as ac:
                s_login = await ac.post(
                    "/api/auth/login",
                    json={"email": "aarav@ait.edu", "password": "Envision@2026"},
                )
                assert s_login.status_code == 200
                student_token = s_login.json()["access_token"]

                v_login = await ac.post(
                    "/api/auth/login",
                    json={"email": "volunteer1@envision.edu", "password": "Envision@2026"},
                )
                assert v_login.status_code == 200
                vol_token = v_login.json()["access_token"]

                qr_resp = await ac.get(
                    "/api/students/me/qr",
                    headers={"Authorization": f"Bearer {student_token}"},
                )
                assert qr_resp.status_code == 200
                qr_token = qr_resp.json()["qr_token"]

                num_listeners = 200
                ready_events = [asyncio.Event() for _ in range(num_listeners)]
                received_updates: list[dict[str, Any]] = []
                stop_event = asyncio.Event()

                async def _listener(idx: int) -> None:
                    async with _open_sse_stream(
                        app,
                        f"/api/live/graph-stream?token={student_token}",
                    ) as stream:
                        assert stream.status_code == 200
                        lines = stream.aiter_lines()
                        first = await _read_next_sse_event(lines, timeout=5.0)
                        assert first["event"] == "graph_update"
                        first_data = json.loads(first["data"])
                        assert first_data["summary_kpis"]["total_registered_students"] >= 2005
                        ready_events[idx].set()

                        upd = await _read_next_sse_event(lines, timeout=5.0)
                        assert upd["event"] == "graph_update"
                        received_updates.append(json.loads(upd["data"]))
                        await stop_event.wait()

                tasks = [asyncio.create_task(_listener(i)) for i in range(num_listeners)]
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(ev.wait() for ev in ready_events)),
                        timeout=8.0,
                    )
                    assert aggregator.subscriber_count == num_listeners

                    await asyncio.sleep(0.05)
                    sub_resp = await ac.post(
                        "/api/volunteer/participation",
                        headers={
                            "Authorization": f"Bearer {vol_token}",
                            "Idempotency-Key": "e2e-200-sse-broadcast",
                        },
                        json={"qr_token": qr_token, "game_id": 1, "result": "winner", "notes": "sse fanout"},
                    )
                    assert sub_resp.status_code == 200, sub_resp.text

                    deadline = time.perf_counter() + 5.0
                    while len(received_updates) < num_listeners and time.perf_counter() < deadline:
                        await asyncio.sleep(0.01)

                    assert len(received_updates) == num_listeners
                    for payload in received_updates:
                        assert payload["summary_kpis"]["total_points_distributed"] == 10
                        assert payload["winner_status"]["winning_college"]["college_code"] == "AIT"
                finally:
                    stop_event.set()
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)

                await asyncio.sleep(0.05)
                assert aggregator.subscriber_count == 0

    asyncio.run(_run())
