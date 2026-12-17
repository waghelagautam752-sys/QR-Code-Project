import hashlib
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import time
from urllib.parse import quote, urlencode
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.db import Database
from backend.app.main import create_app
from backend.app.otp import OTPConfig, OTPLimit, OTPQueue
from backend.whatsapp_worker import CloudSender, dispatch, run

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (ROOT / "database" / "whatsapp_otp.sql").read_text()


class Clock:
    now = 100_000.0

    def __call__(self):
        return self.now


@pytest.fixture(params=["sqlite", "postgres"])
def queue(request, tmp_path):
    clock = Clock()
    if request.param == "sqlite":
        db = Database(f"sqlite:///{tmp_path / 'otp.db'}")
        db.init_schema()
        db.apply_sqlite_script(MIGRATION)
        yield OTPQueue(db, OTPConfig("k" * 40, per_day=2100, sends_per_second=4), clock)
        return
    url = os.getenv("OTP_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set OTP_TEST_POSTGRES_URL to also validate against PostgreSQL")
    schema = "otp_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as raw:
        raw.execute(f"CREATE SCHEMA {schema}")
        sep = "&" if "?" in url else "?"
        db = Database(url + sep + urlencode({"options": f"-c search_path={schema}"}, quote_via=quote))
        try:
            db.init_schema((ROOT / "database" / "schema.sql").read_text())
            db.init_schema(MIGRATION)
            yield OTPQueue(db, OTPConfig("k" * 40, per_day=2100, sends_per_second=4), clock)
        finally:
            db._pg_pool.close()
            raw.execute(f"DROP SCHEMA {schema} CASCADE")


def make_students(queue, count):
    with queue.db.transaction() as conn:
        college = conn.insert_and_get_id("INSERT INTO colleges (name, code) VALUES ('College', 'C')")
        if count < 10:
            return [conn.insert_and_get_id(
                "INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token) "
                "VALUES (?, 'Student', 'unused', 'student', ?, ?)", (f"{i}@college.edu", college, f"QR-{i}")
            ) for i in range(count)]
        for i in range(0, count, 100):
            end = min(i + 100, count)
            conn.execute(
                "INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token) VALUES "
                + ", ".join("(?, 'Student', 'unused', 'student', ?, ?)" for _ in range(i, end)),
                tuple(value for n in range(i, end) for value in (f"{n}@college.edu", college, f"QR-{n}")),
            )
        return [r["id"] for r in conn.fetchall("SELECT id FROM users ORDER BY id")]


def key():
    return str(uuid4())


def graph(client):
    return CloudSender(client, version="v23.0", phone_id="42", token="mock", template="envision_auth", language="en_US")


def test_parallel_idempotency_claim_and_verification(queue):
    first, second = make_students(queue, 2)
    request_id = key()
    phone = "+12025550100"
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: queue.enqueue(first, phone, request_id), range(8)))
        assert len(set(ids)) == 1
        assert sum(job is not None for job in pool.map(lambda _: queue.claim_next()[0], range(8))) == 1
        job_id = ids[0]
        assert not queue.verify(second, job_id, queue.code(job_id))
        assert sum(pool.map(lambda _: queue.verify(first, job_id, queue.code(job_id)), range(8))) == 1
    with pytest.raises(ValueError):
        queue.enqueue(first, "+12025550101", request_id)
    with pytest.raises(OTPLimit):
        queue.enqueue(second, phone, key())
    assert queue.status(first, job_id) == "verified"


def test_resend_expiry_and_guess_limit(queue):
    user, = make_students(queue, 1)
    old = queue.enqueue(user, "+12025550100", key())
    queue.clock.now += 61
    new = queue.enqueue(user, "+12025550100", key())
    assert queue.claim_next()[0]["id"] == new
    assert queue.status(user, old) == "expired"
    correct = queue.code(new)
    wrong = "111111" if correct != "111111" else "222222"
    for _ in range(5):
        assert not queue.verify(user, new, wrong)
    assert not queue.verify(user, new, correct)
    queue.clock.now += 301
    assert queue.status(user, new) == "expired"
    never = queue.enqueue(user, "+12025550100", key())
    queue.clock.now += 901
    assert queue.claim_next()[0] is None
    queue.cleanup()
    with queue.db.connection() as conn:
        assert conn.fetchone("SELECT phone FROM whatsapp_otp WHERE id = ?", (never,))["phone"] is None


def test_provider_backoff_and_no_retry_for_uncertain_outcome(queue):
    first, second, third = make_students(queue, 3)
    a = queue.enqueue(first, "+12025550100", key())
    # Establish FIFO order instead of tying on timestamps and sorting by random UUID.
    queue.clock.now += 1
    b = queue.enqueue(second, "+12025550101", key())
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "9"}),
        httpx.ReadTimeout("mock timeout"),
        httpx.Response(200, json={"messages": [{"id": "mock"}]}),
    ])

    def provider(req):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        assert dispatch(queue, graph(client), queue.claim_next()[0]) == "throttled"
        queue.clock.now += 8.9
        assert queue.claim_next()[0] is None
        queue.clock.now += 0.1
        job = queue.claim_next()[0]
        assert job["id"] == b
        assert dispatch(queue, graph(client), job) == "unknown"
        queue.clock.now += 0.25
        job = queue.claim_next()[0]
        assert job["id"] == a and job["attempts"] == 2
        assert dispatch(queue, graph(client), job) == "accepted"
    c = queue.enqueue(third, "+12025550102", key())
    queue.clock.now += 1
    assert queue.claim_next()[0]["id"] == c
    queue.clock.now += 121
    queue.cleanup()
    assert queue.status(third, c) == "unknown"
    assert queue.claim_next()[0] is None
    assert queue.status(second, b) == "unknown"


def test_cap_counts_previous_day_jobs(queue):
    first, second = make_students(queue, 2)
    queue.config = OTPConfig("k" * 40, per_day=1)
    queue.enqueue(first, "+12025550100", key())
    queue.clock.now += 86401
    with pytest.raises(OTPLimit):
        queue.enqueue(second, "+12025550101", key())
    queue.clock.now += 3600
    assert queue.enqueue(second, "+12025550101", key())


def test_dry_run_2001_distinct_otp_sends(queue):
    count = 2001
    # Event rehearsal only: keep conservative production defaults and tune to the Meta account.
    queue.config = OTPConfig("k" * 40, per_day=2100, sends_per_second=8)
    students = make_students(queue, count)
    ids = [queue.enqueue(user, f"+1202555{n:04d}", key()) for n, user in enumerate(students)]
    seen = set()
    recipients = set()
    start = queue.clock.now

    def provider(req):
        payload = json.loads(req.content)
        assert req.url.path == "/v23.0/42/messages"
        job_id = payload["biz_opaque_callback_data"]
        assert job_id not in seen
        seen.add(job_id)
        recipients.add(payload["to"])
        assert all(part["parameters"][0]["text"] == queue.code(job_id) for part in payload["template"]["components"])
        return httpx.Response(200, json={"messages": [{"id": "mock"}]})

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        sender = graph(client)
        for _ in ids:
            job, _ = queue.claim_next()
            assert job
            assert queue.claim_next() == (None, 0.125)
            assert dispatch(queue, sender, job) == "accepted"
            queue.clock.now += 0.125
        assert queue.claim_next()[0] is None
    assert seen == set(ids) and len(recipients) == count
    assert queue.clock.now - start <= 300
    with queue.db.connection() as conn:
        assert conn.fetchone("SELECT COUNT(*) AS n FROM whatsapp_otp WHERE phone IS NOT NULL")["n"] == 0


def test_worker_run_loop(queue):
    students = make_students(queue, 3)
    queue.clock = time.time
    queue.config = OTPConfig("k" * 40, sends_per_second=20)
    jobs = {user: queue.enqueue(user, f"+1202555010{n}", key()) for n, user in enumerate(students)}
    stop = Event()
    provider = httpx.MockTransport(lambda _: httpx.Response(200, json={"messages": [{"id": "mock"}]}))
    with httpx.Client(transport=provider) as client, ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(run, queue, graph(client), stop, 2)
        try:
            end = time.monotonic() + 5
            while time.monotonic() < end and not result.done():
                if all(queue.status(user, job) == "accepted" for user, job in jobs.items()):
                    break
                time.sleep(0.02)
            assert all(queue.status(user, job) == "accepted" for user, job in jobs.items())
        finally:
            stop.set()
        result.result()


def test_api_and_signed_webhook(monkeypatch, tmp_path):
    monkeypatch.setenv("WHATSAPP_OTP_ENABLED", "1")
    monkeypatch.setenv("WHATSAPP_OTP_KEY", "k" * 40)
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "42")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "mock-app-secret")
    monkeypatch.setenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "mock-verify-token")
    app = create_app(Settings(database_url=f"sqlite:///{tmp_path / 'api.db'}", redis_url="", jwt_secret="j" * 40),
                     seed_on_startup=True, enable_rate_limit=True)
    app.state.limiter.reset()
    queue = app.state.otp_queue
    with TestClient(app) as client:
        base = "/api/v1/whatsapp-otp"
        assert client.get(base + "/enabled").status_code == 401
        login = client.post("/api/v1/auth/login", json={"email": "aarav@ait.edu", "password": "Envision@2026"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        body = {"phone": "+12025550100", "request_id": key(), "consent": False}
        assert client.post(base + "/challenges", json=body, headers=headers).status_code == 400
        body["consent"] = True
        res = client.post(base + "/challenges", json=body, headers=headers)
        assert res.status_code == 202
        job_id = res.json()["challenge_id"]
        assert queue.claim_next()[0]["id"] == job_id
        path = base + "/challenges/" + job_id
        callback = {"biz_opaque_callback_data": job_id, "status": "delivered"}
        webhook = base + "/webhook"
        assert client.get(webhook, params={"hub.mode": "subscribe", "hub.verify_token": "mock-verify-token",
                                           "hub.challenge": "c123"}).text == "c123"

        def send_status(callback):
            change = {"field": "messages", "value": {"metadata": {"phone_number_id": "42"}, "statuses": [callback]}}
            data = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [change]}]}).encode()
            sig = "sha256=" + hmac.new(b"mock-app-secret", data, hashlib.sha256).hexdigest()
            assert client.post(webhook, content=data).status_code == 403
            assert client.post(webhook, content=data, headers={"X-Hub-Signature-256": sig}).status_code == 204

        send_status(callback)
        send_status({**callback, "status": "sent"})
        assert client.get(path, headers=headers).json() == {"status": "delivered"}
        code = {"code": queue.code(job_id)}
        assert client.post(path + "/verify", json=code, headers=headers).status_code == 200
        assert client.post(path + "/verify", json=code, headers=headers).status_code == 400
        assert client.get(base + "/enabled", headers=headers).json() == {
            "enabled": True, "latest": {"challenge_id": job_id, "status": "verified"},
        }
