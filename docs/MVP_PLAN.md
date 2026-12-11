# Envision MVP Implementation Plan

**Goal:** a deployable, secure MVP for the Envision 2026 event, built in small verifiable steps, with the foundations to scale later.

**Current baseline:** FastAPI + Uvicorn, PostgreSQL/SQLite, Redis-optional cache, SlowAPI rate limiting, Argon2 + JWT, transactional scoring with a unique award guard, audit log, role-isolated frontend, Docker Compose, **14 passing backend tests**.

---

## 1. How to read this plan

Each phase has a goal, ordered steps, acceptance criteria and an effort estimate. A phase is only complete when its acceptance criteria are observed and recorded, not when the code is written.

| Symbol | Meaning |
|---|---|
| S | Small: hours |
| M | Medium: 1–3 days |
| L | Large: a week or more |
| ✅ | Done in the current codebase |
| 🔜 | Planned, not implemented |

---

## 2. Technology decision matrix

The stack suggestions were evaluated against one question: **does this help an 800-person event now, or does it only help at 10K+?** Adopt now means low risk and immediate value. Plan means keep the seam, defer the machinery.

| Area | Suggested | Decision | Why |
|---|---|---|---|
| Rate limiting | SlowAPI | **✅ Adopt now** | Implemented: API-scoped middleware, per-route limits, optional Redis storage. |
| Web server | Uvicorn (or Gunicorn + Uvicorn workers) | **✅ Use Uvicorn** | Already the server in `Dockerfile` and `run_server.py`. Use `--workers 2` on the event instance; Gunicorn adds nothing at this size. |
| Proxy headers | X-Forwarded-For | **✅ Adopt now** | Uvicorn runs with `--proxy-headers`; `FORWARDED_ALLOW_IPS` must name the proxy so per-IP limits see real clients. |
| Security headers | CSP, HSTS, etc. | **✅ Adopt now (partial)** | `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy` and HSTS-on-HTTPS are set. A tested CSP is a later step. |
| Brute-force protection | Login throttling | **✅ Adopt now** | Login and registration are 5/min per IP through SlowAPI. |
| Race conditions | `SELECT FOR UPDATE` + unique constraints | **✅ Adopt now** | `UNIQUE(student_id, game_id)` is authoritative; a Postgres row lock serializes same-student submissions. SQLite already uses `BEGIN IMMEDIATE`. |
| Health check | `/health` for DB and Redis | **✅ Adopt now** | `/api/v1/health` now reports `database_active` and `redis_active`. |
| Reverse proxy / TLS | Nginx, Caddy or Traefik | **🔜 Adopt before the event** | Required for phone camera access (HTTPS) and real client IPs. Caddy is the smallest option. |
| Connection pooling | SQLAlchemy/Redis pools or PgBouncer | **🔜 Plan: Phase 2** | `db.py` opens one connection per request. `psycopg_pool` (or PgBouncer) is the first scaling fix. |
| ORM & migrations | SQLAlchemy + Alembic | **🔜 Plan: migrations now, ORM later** | Raw parameterized SQL is explicit and small. Add Alembic (SQL migrations) before the next schema change; do not rewrite to an ORM for this event. |
| Async DB drivers | asyncpg / aiosqlite | **🔜 Defer** | Sync psycopg is adequate at 800. Revisit when a load test shows worker blocking or at the 10K stage. |
| Config | pydantic-settings | **🔜 Plan: low priority** | The dataclass reads env correctly. Migrate when config grows or when typed validation is needed. |
| CORS | CORSMiddleware | **Not needed now** | Frontend and API are same-origin. Add only if they are split across origins. |
| JWT lifecycle | Refresh rotation / blacklist | **🔜 Plan: Phase 3** | An 8-hour token fits a one-day event. Refresh + revocation matters for multi-day or high-security deployments. |
| QR security | HMAC signature / short-lived nonce | **🔜 Plan: Phase 3** | Current QR is a high-entropy token checked server-side. A signed, expiring proof limits screenshot sharing. |
| Static hosting | FastAPI vs Nginx/CDN | **Keep FastAPI now** | The asset set is small; a CDN is unnecessary at this scale. Reverse proxy can serve static files later. |
| Structured logging / Sentry | Central logs, error tracking | **🔜 Plan: Phase 4** | Needed for event-day debugging; no PII in logs. |
| Backups | Automated PostgreSQL backups | **🔜 Plan: Phase 2/6** | `pg_dump` + Neon branch/restore before the event, and a restore drill. |

**Explicitly rejected for now:** Kubernetes, Kafka, microservices, sharding, read replicas, event sourcing, a full ORM/async rewrite. Each has a trigger in the scale documents.

---

## 3. MVP definition

The MVP is the smallest system that can safely run the event:

1. A student registers and receives a working QR pass.
2. A volunteer scans it, verifies eligibility, and records a result once.
3. Duplicate, concurrent and unauthorized submissions are impossible or rejected.
4. Admins can see college totals, resolve disputes and reverse mistakes with an audit trail.
5. It runs over HTTPS on real phones, survives a backend restart, and has a tested backup.
6. It has been load-tested at the 800-person profile and rehearsed end to end.

Everything below is ordered to reach that definition.

---

## 4. Phase 0 — Baseline and guardrails ✅

**Goal:** a trustworthy, tested starting point.

Steps (complete):
- [x] Role-based auth and JWT sessions.
- [x] QR issuance and verification.
- [x] Transactional scoring with idempotency and unique constraints.
- [x] Audit log and admin correction/reversal.
- [x] Redis-optional cache with in-memory fallback.
- [x] SlowAPI rate limiting (API-scoped, per-route, optional Redis).
- [x] Security headers and DB/Redis health reporting.
- [x] Uvicorn proxy-header support.
- [x] 14 passing backend tests.

**Acceptance:** `python -m pytest -q` → 14 passed. ✅

---

## 5. Phase 1 — HTTPS and reverse proxy (S, before the event)

**Goal:** the phone camera works and rate limits see real client IPs.

Why: browsers only allow camera access on HTTPS (or localhost). Volunteers scan on phones.

Steps:
1. Choose Caddy (simplest) or Nginx.
2. Add a proxy service to `docker-compose.yml` (or a host-level proxy).
3. Terminate TLS at the proxy and forward to `app:8000`.
4. Set `FORWARDED_ALLOW_IPS` to the proxy address/network, not `*`, unless the app port is private.
5. Serve the app only through the proxy in production.
6. Verify `https://<host>/api/v1/health` and a real camera scan.

Reference Caddyfile:

```caddyfile
envision.example.com {
    reverse_proxy app:8000
}
```

Nginx equivalent:

```nginx
server {
    listen 443 ssl http2;
    server_name envision.example.com;
    ssl_certificate     /etc/ssl/certs/envision.pem;
    ssl_certificate_key /etc/ssl/private/envision.key;

    location / {
        proxy_pass http://app:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

**Acceptance:** camera opens on a phone over the venue network; `client.host` in logs is the phone IP, not the proxy; HTTP redirects to HTTPS.

---

## 6. Phase 2 — Data durability and pooling (M)

**Goal:** survive a crowd without connection exhaustion, and never lose scores.

Steps:
1. Add `psycopg_pool.ConnectionPool` for PostgreSQL (min 1, max 10), return connections on exit, close the pool on shutdown. Keep the SQLite path unchanged.
2. Add pool metrics to the health endpoint (`pool_used`, `pool_max`).
3. Introduce Alembic for SQL-only migrations (baseline = current `schema.sql`), or a numbered SQL migration folder. Stop editing the live schema by hand.
4. Add indexes for real query paths: `participations(created_at)`, `audit_logs(actor_id, created_at)`.
5. Backups: `pg_dump` before the event and a restore into a scratch database. Neon users can also use branch/restore.
6. Test: pool exhaustion scenario and restore drill.

**Acceptance:** 50 concurrent check-ins with p95 < 500 ms on the event instance; no "too many connections"; restore produces a working database; migrations apply forward and backward on a copy.

---

## 7. Phase 3 — Session and QR hardening (M)

**Goal:** a leaked QR or token is short-lived or revocable.

Steps:
1. Decide the session model: keep JWT (8 h) or move to HttpOnly cookies. If JWT stays, document the XSS trade-off and add `samesite`/`httponly` where applicable.
2. Add refresh tokens or a Redis revocation list for logout and admin disable.
3. Change the student QR from a static token to a signed, short-lived proof: `ticket_id.expiry.nonce.HMAC`, validated server-side; keep the DB token as the fallback for help-desk display.
4. Regenerate the QR on the student dashboard before expiry; do not cache it past expiry.
5. Add CSRF protection if cookies are used.
6. Test: expired proof, tampered proof, revoked session, replayed proof.

**Acceptance:** a QR screenshot stops working after the configured TTL; a logged-out or disabled user gets 401; no PII in the QR.

---

## 8. Phase 4 — Observability and operations (S–M)

**Goal:** the event team can see and debug problems in minutes.

Steps:
1. Structured JSON logs with a request id, route, status, latency and actor id (never email, phone, token or password).
2. Sentry (or equivalent) for exceptions, with PII scrubbing.
3. Uptime check on `/api/v1/health` every minute.
4. Metrics: request rate, p50/p95/p99, 401/403/429/5xx counts, DB pool usage, Redis status.
5. A one-page runbook: cold start, DB down, Redis down, 429 storm, scanner failure, rollback.
6. A tested rollback command.

**Acceptance:** a forced exception appears in the error tracker with a request id; one request id can be traced through the logs; the on-call checklist is rehearsed.

---

## 9. Phase 5 — Event resilience (M–L)

**Goal:** a flaky venue network does not lose scans.

Steps:
1. Offline-first volunteer scanner: write each scan to IndexedDB with a client idempotency key before sending.
2. Replay queue with exponential backoff + jitter, capped; respect `Retry-After` on 429.
3. Distinguish retryable (network, 5xx, 429) from final (event paused, invalid QR, booth mismatch) errors.
4. Local duplicate guard on student + game + result.
5. Event kill switch (`live / paused / closed`) checked server-side.
6. A manual code-entry fallback and a printed backup sheet.
7. Rehearse: airplane mode → 20 scans → reconnect → zero double awards and zero lost scans.

**Acceptance:** the drill above passes on real Android phones; the queue survives reload and logout; a paused event refuses scans with a clear message.

---

## 10. Phase 6 — Load test and event rehearsal (M)

**Goal:** the plan is proven, not assumed.

Steps:
1. Seed a staging event with 800 students, 10 games and 20K scans.
2. Write k6 scenarios: event-start burst (200 rps), sustained (50 rps), concurrent check-in, offline replay, 2-hour soak.
3. Run against the real deployment (proxy + pool + database).
4. Record p50/p95/p99, error rate, CPU, memory, DB connections and Redis ops.
5. Fix the first bottleneck found; rerun.
6. Full rehearsal: registration → scan → score → leaderboard → correction → export.
7. Go/no-go review using the acceptance table.

**Acceptance:** p95 API < 300 ms, check-in < 500 ms, error rate < 1% at the 800 profile, zero double awards, zero lost queued scans.

---

## 11. Phase 7 — Scale foundations (deferred, not for this event)

Only after a measured trigger, and without changing the product contract:

| Trigger | Next step |
|---|---|
| API CPU > 65% sustained | Add instances behind the load balancer |
| DB connections > 80% of pool | PgBouncer or pool tuning |
| DB CPU > 70% sustained | Index review, then read replica |
| `participations` > 5M rows | Partition by event/month, archive |
| Multiple API instances need shared limits | `RATE_LIMIT_STORAGE_URI=redis://…` |
| Async driver clearly needed | Migrate `db.py` to asyncpg/aiosqlite behind the same interface |
| Schema churn becomes painful | Alembic (already added in Phase 2) |
| More deployments need models | Introduce SQLAlchemy incrementally |

**Do not** add Kubernetes, Kafka, sharding, microservices or multi-region before these triggers.

---

## 12. Definition of done (event MVP)

- [ ] HTTPS scanning works on a real phone.
- [ ] 14+ backend tests pass, plus new rate-limit, health and header tests.
- [ ] Load test at the 800 profile recorded with evidence.
- [ ] Concurrent double-scan test: exactly one award.
- [ ] Offline drill: no lost scans, no double awards.
- [ ] Backup taken and restore verified.
- [ ] Demo passwords changed; `JWT_SECRET` rotated.
- [ ] Runbook printed; rollback rehearsed.
- [ ] No PII in QR, logs or API responses.
- [ ] Admin sign-off on go/no-go.

---

## 13. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Venue Wi-Fi overload | Lost scans | Offline queue, hotspots, manual fallback |
| Proxy misconfigured | Per-IP limits block everyone | Set `FORWARDED_ALLOW_IPS` correctly; verify logs |
| Connection exhaustion | 503 during peak | Pooling, small per-worker pool, PgBouncer |
| Shared NAT IP hits 429 | Volunteers blocked | Tune limits or per-account buckets |
| No restore drill | Data loss on failure | Phase 2 backup/restore |
| Scope creep into 100K features | Event not ready | This plan's deferred list |
