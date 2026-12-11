# Envision

**A QR-based inter-college event platform where every valid game result earns points for the student's college.**

Students carry a QR pass, volunteers scan and score them at assigned games, and admins run the competition from an audited dashboard. The competition is strictly **college versus college**; there is no public individual leaderboard.

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15%2B-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Tests](https://img.shields.io/badge/tests-14%20passing-2ea44f?style=flat-square)](#11-testing)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](Dockerfile)

> Run at **800**. Build like **100,000**.

---

## Contents

**Part I — Product**
1. [Overview](#1-overview)
2. [Scoring model](#2-scoring-model)
3. [Users and portals](#3-users-and-portals)

**Part II — Engineering**
4. [Architecture](#4-architecture)
5. [Data model and invariants](#5-data-model-and-invariants)
6. [Technology stack and versions](#6-technology-stack-and-versions)
7. [Getting started](#7-getting-started)
8. [Environment variables](#8-environment-variables)
9. [API reference](#9-api-reference)
10. [Security model](#10-security-model)
11. [Testing](#11-testing)

**Part III — Delivery**
12. [Deployment](#12-deployment)
13. [MVP implementation plan](#13-mvp-implementation-plan)
14. [Scale foundations: 800 now, 100K later](#14-scale-foundations-800-now-100k-later)

**Part IV — Operations**
15. [Running an 800-person event](#15-running-an-800-person-event)
16. [Troubleshooting runbook](#16-troubleshooting-runbook)
17. [Cost plan](#17-cost-plan)

**Part V — Status and reference**
18. [Status and evidence](#18-status-and-evidence)
19. [Project structure](#19-project-structure)
20. [Contributing and version control](#20-contributing-and-version-control)
21. [License](#21-license)

---

# Part I — Product

## 1. Overview

Envision is an inter-college fest platform. Students participate in games, volunteers verify each participant with a QR scan, and points accumulate to colleges. The winning college is announced by the organizers.

**What it replaces:** paper registers and spreadsheets, which cause queues, duplicate entries, arithmetic disputes and delayed results.

**Goals**

- Register a student and show a working QR pass in under two minutes.
- Scan and award points in seconds, even on a weak network.
- Never award the same ticket twice for the same game and result.
- Attribute every award, correction and reversal.
- Run an 800-person event on free-tier infrastructure with a documented fallback.
- Keep attendee PII out of QR payloads, logs and assistant context.

**Non-goals:** public student rankings, ticket sales, native mobile apps, AI-generated UI, and an AI agent in the check-in path.

## 2. Scoring model

| Outcome | Points |
|---|---|
| Winner of a game | **10** |
| Other eligible participant | **5** |

`College Total Score = Σ valid points of all students in that college`

- A student participates in a given game **once** (`UNIQUE(student_id, game_id)`).
- Ties are explicit: the winner endpoint returns `is_tie: true` and `tied_colleges` rather than silently choosing.
- Invalidated or corrected records stop counting immediately and remain auditable.

## 3. Users and portals

| Role | Logs in with | Can do | Cannot do |
|---|---|---|---|
| **Student** | Email + password | See own QR pass, own per-game history | See totals, ranks, other students |
| **Volunteer** | Email + password | Scan QR, verify eligibility, submit result for assigned games | Act on unassigned games, edit scores |
| **Admin** | Email + password | Everything: leaderboard, winner/tie, corrections, users, audit | — |

### Student portal
- Self-registration with automatic QR pass generation.
- QR rendered as a crisp SVG (ISO/IEC 18004).
- Own history and points only.

### Volunteer portal
- Only assigned games.
- Camera scanner: native `BarcodeDetector`, `jsQR` fallback.
- In-flight lock and cooldown against duplicate reads.
- Result selection: winner (10) or participant (5).

### Admin portal
- College stats, ranked leaderboard, winner/tie banner.
- Individual records with correct/reverse actions.
- User and volunteer creation.
- Audit log.

---

# Part II — Engineering

## 4. Architecture

```text
┌──────────────────────────────────────────────────────────────────┐
│  Browser:  student  ·  volunteer (camera)  ·  admin               │
│  frontend/*.html + css/styles.css + js modules                    │
└───────────────────────────┬──────────────────────────────────────┘
                            │ JSON / JWT (Authorization: Bearer)
┌───────────────────────────▼──────────────────────────────────────┐
│  FastAPI (backend/app/main.py)                                    │
│  ├── SlowAPI rate limiting (per IP, per route)                   │
│  ├── security headers middleware                                 │
│  ├── routers: auth · students · volunteers · admin               │
│  ├── security.py: Argon2 · JWT · require_student/volunteer/admin  │
│  ├── services.py: QR verify · score · leaderboard · audit        │
│  └── cache.py: leaderboard/stat cache + invalidation             │
└───────────────┬──────────────────────────────┬───────────────────┘
                │                              │
┌───────────────▼──────────────┐  ┌────────────▼──────────────────┐
│  PostgreSQL                  │  │  Redis (optional)             │
│  colleges · users · games    │  │  leaderboard/stats cache      │
│  volunteer_game_assignments │  │  SlowAPI counters             │
│  participations · audit_logs│  │  (fallback: in-memory)        │
└──────────────────────────────┘  └───────────────────────────────┘

Local/tests: same app on SQLite with an in-memory cache.
Server: Uvicorn (proxy headers supported for real client IPs).
```

**Design principles**

- Server-side authorization on every resource; the client is never trusted for roles, ids or points.
- Points are computed by the server, never accepted from the client.
- One transaction per score submission; the unique constraint is the final guard.
- Audit before responding.
- The AI assistant, if ever added, is read-mostly and off this path.

## 5. Data model and invariants

| Table | Purpose | Key constraints |
|---|---|---|
| `colleges` | Participating colleges | `UNIQUE(name)`, `UNIQUE(code)` |
| `users` | Students, volunteers, admins | `UNIQUE(email)`, `UNIQUE(qr_token)`, role check, student must have college + QR |
| `games` | Games/booths | `UNIQUE(name)` |
| `volunteer_game_assignments` | Volunteer → game scope | `UNIQUE(volunteer_id, game_id)` |
| `participations` | One award record | `UNIQUE(student_id, game_id)`, `UNIQUE(idempotency_key)`, `points` matches `result` |
| `audit_logs` | Append-only history | Actor, action, entity, JSON details |

**Invariants enforced by the database**

- A student cannot be awarded the same game twice, even under concurrency.
- Replaying the same request with the same idempotency key returns the original record.
- Winner records are exactly 10 points; participant records exactly 5.
- Deleting a student, game or volunteer with records is restricted.
- Every score change writes an audit row in the same transaction.

## 6. Technology stack and versions

| Layer | Technology | Notes |
|---|---|---|
| Language | Python 3.10+ | Docker image uses 3.11 |
| API | FastAPI + Pydantic v2 | OpenAPI at `/docs` |
| Server | Uvicorn | `--proxy-headers`, 2 workers on 512 MB |
| Database | PostgreSQL 15+ | `database/schema.sql` |
| Local/tests | SQLite (WAL, FKs on) | Same SQL surface via `db.py` |
| Cache/limits | Redis 7+ · SlowAPI | In-memory fallback |
| Frontend | Vanilla HTML/CSS/JS | No build step |
| QR | SVG generation · `BarcodeDetector` / `jsQR` | Display + scan |
| Auth | Argon2 · HS256 JWT | 8-hour default |
| Tests | pytest + httpx | 14 passing |
| Packaging | Docker · Docker Compose | Postgres + Redis + app |

**Runtime versions**

| Component | Required | Repository default | Verified |
|---|---|---|---|
| Python | 3.10+ | Docker: 3.11-slim | 3.13.7 |
| PostgreSQL | 15+ | Docker: postgres:16-alpine | Not run here (SQLite tests) |
| Redis | 7+ (optional) | Docker: redis:7-alpine | Not run here (in-memory) |
| Node.js | 18+ (optional) | — | 22.11.0 |

**Python dependencies (`requirements.txt`)**

| Package | Declared | Verified here |
|---|---|---|
| `fastapi` | `>=0.115.0` | 0.165.0 |
| `uvicorn[standard]` | `>=0.30.0` | 0.54.0 |
| `pydantic` | `>=2.7.0` | 2.12.4 |
| `argon2-cffi` | `>=23.1.0` | 25.1.0 |
| `psycopg[binary]` | `>=3.2.0` | Not installed (SQLite used) |
| `redis` | `>=5.0.0` | Not installed (in-memory used) |
| `slowapi` | `>=0.1.9` | 0.1.10 |
| `httpx` | `>=0.27.0` | 0.28.1 |
| `pytest` | `>=8.0.0` | 9.2.0 |

## 7. Getting started

**Prerequisites:** Python 3.10+ (or Docker), plus PostgreSQL/Redis only for the full stack.

### Option A — Docker Compose (full stack)

```bash
cp .env.example .env
docker compose up --build
```

- App: http://localhost:8000
- API docs: http://localhost:8000/docs
- PostgreSQL initializes from `database/schema.sql`.

### Option B — Local Python (fastest)

The app defaults to SQLite and an in-memory cache, so no services are required:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt

python backend/run_server.py
# or: uvicorn backend.app.main:app --reload
```

Demo data seeds automatically when the database is empty.

To use PostgreSQL and Redis:

```bash
cp .env.example .env      # edit DATABASE_URL / REDIS_URL / JWT_SECRET
psql "$DATABASE_URL" -f database/schema.sql
python backend/run_server.py
```

### Option C — Tests only

```bash
pip install -r requirements.txt
python -m pytest -v
```

**Demo credentials** (seeded only when empty; change before a real event):

| Role | Email | Password |
|---|---|---|
| Admin | `admin@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer1@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer2@envision.edu` | `Envision@2026` |
| Student | `aarav@ait.edu` | `Envision@2026` |

Seeded colleges: `AIT`, `BEC`, `CRU`. Seeded games: Football, Quiz Competition, Code Sprint, Robotics Arena.

## 8. Environment variables

| Variable | Required | Default | Used by | Purpose |
|---|---|---|---|---|
| `DATABASE_URL` | Production | `sqlite:///./envision.db` | API | PostgreSQL URL in production; SQLite for local/tests |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Cache | Cache backend; falls back to memory |
| `JWT_SECRET` | **Yes** in production | dev secret | Auth | Strong random value (`python -c "import secrets;print(secrets.token_urlsafe(48))"`) |
| `JWT_EXP_MINUTES` | No | `480` | Auth | Session lifetime |
| `CACHE_TTL_SECONDS` | No | `60` | Cache | Leaderboard/stat TTL |
| `RATE_LIMIT_REQUESTS` | No | `120` | SlowAPI | Requests per window per IP on `/api/` |
| `RATE_LIMIT_WINDOW_SECONDS` | No | `60` | SlowAPI | Window length |
| `RATE_LIMIT_STORAGE_URI` | No | `memory://` | SlowAPI | `memory://` one instance; `redis://…` many |
| `FORWARDED_ALLOW_IPS` | Behind proxy | `127.0.0.1` | Uvicorn | Trusted proxy IPs/CIDRs for `X-Forwarded-For` |
| `HOST` | No | `127.0.0.1` | `run_server.py` | Bind address |
| `PORT` | No | `8000` | `run_server.py` | Bind port |

Docker Compose also defines `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` for the database container; the app does not read them directly.

**What you need by goal**

| Goal | Requirements |
|---|---|
| Run locally in 2 minutes | Python 3.10+ and `pip install -r requirements.txt` |
| Run the full stack | Docker + Docker Compose |
| Production database | PostgreSQL 15+ URL (Neon, Render, Supabase…) |
| Shared rate limits | Redis 7+ and `RATE_LIMIT_STORAGE_URI=redis://…` |
| Phone camera scanning | HTTPS reverse proxy (camera is blocked on plain HTTP) |
| Frontend syntax check | Node.js 18+ |
| Backend tests | pytest only (SQLite + in-memory) |

## 9. API reference

Base URL `/api/v1` · interactive docs `/docs`. All protected routes require `Authorization: Bearer <token>`.

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/login` · `POST /auth/register` · `GET /auth/me` · `GET /auth/colleges` |
| Student | `GET /students/me` · `GET /students/me/qr` · `GET /students/me/participation` |
| Volunteer | `GET /volunteers/me/games` · `POST /qr/verify` · `POST /participation` |
| Admin | `GET /admin/dashboard` · `/colleges/scores` · `/leaderboard/colleges` · `/leaderboard/students` · `/winner` · `/games` · `/audit-logs` · `POST /admin/users` · `PATCH /admin/participation/{id}` |
| Health | `GET /health` |

**Health response**

```json
{ "status": "ok", "project": "Envision", "database_active": true, "redis_active": false }
```

`status` becomes `degraded` when the database check fails.

**Rate limits (SlowAPI)**

| Scope | Limit |
|---|---|
| All `/api/` | 120/min (configurable) |
| Login / register | 5/min |
| QR verify | 30/min |
| Participation submit | 60/min |
| Admin user creation | 10/min |
| Admin correction | 30/min |

Exceeding a limit returns **429**. Static assets and HTML pages are not counted.

**Errors:** `400` invalid input · `401` unauthenticated · `403` wrong role · `404` unknown resource · `409` duplicate participation · `429` rate limited · `503` dependency unavailable.

## 10. Security model

**Implemented**

- Argon2 password hashes; HS256 JWT with configurable expiry.
- Role dependencies (`require_student`, `require_volunteer`, `require_admin`); volunteers limited to assigned games.
- Server-computed points; `UNIQUE(student_id, game_id)` and a unique idempotency key; one transaction per submission.
- PostgreSQL row lock on the student during submission; SQLite uses `BEGIN IMMEDIATE`.
- Audit rows for awards, corrections and reversals.
- SlowAPI per-IP limits with optional Redis; security headers (`nosniff`, `DENY`, `Referrer-Policy`, `Permissions-Policy`, HSTS on HTTPS).
- Data minimization: students never receive college totals, ranks or other students' records.
- Parameterized SQL throughout.

**Planned** (see the [MVP plan](#13-mvp-implementation-plan))

- HTTPS reverse proxy in front of the app.
- Short-lived, signed QR proofs (screenshot expiry).
- Refresh-token rotation / revocation list.
- Tested Content-Security-Policy.
- Sentry + structured logs with request ids.
- Connection pooling and restore drills.

## 11. Testing

```bash
python -m pytest -q     # 14 passed
node --check frontend/js/*.js
```

The suite covers: RBAC isolation, unassigned-game rejection, college score aggregation, duplicate and concurrent submission protection, tie handling, correction/reversal, QR verification, personal-email registration, branding, SlowAPI 429 enforcement, health reporting and security headers.

Tests run on SQLite with an in-memory cache. A run against live PostgreSQL + Redis is planned.

---

# Part III — Delivery

## 12. Deployment

### Docker Compose

```bash
cp .env.example .env
docker compose up --build -d
```

### Manual

```bash
psql "$DATABASE_URL" -f database/schema.sql
pip install -r requirements.txt
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
```

### Reverse proxy, HTTPS and client IPs

Phone cameras require HTTPS. Terminate TLS at Caddy/Nginx/Traefik and forward to Uvicorn:

```bash
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 \
  --proxy-headers --forwarded-allow-ips "10.0.0.0/8"
```

```caddyfile
envision.example.com {
    reverse_proxy app:8000
}
```

Set `FORWARDED_ALLOW_IPS` to the proxy network. Use `*` only when port 8000 is not publicly reachable. Without this, every request looks like it comes from the proxy and per-IP limits punish everyone.

The frontend and API are same-origin, so no CORS is configured. If split, add `CORSMiddleware` with explicit origins.

### Managed PostgreSQL on Neon

[Neon](https://neon.tech) is serverless PostgreSQL with a permanent free plan (roughly 100 CU-hours, 1 GB storage and 5 GB egress per project at the time of writing; check current pricing).

1. Create a project and database in the Neon console.
2. Copy the **pooled** connection string:
   ```text
   postgresql://USER:PASSWORD@ep-xxxx-pooler.REGION.aws.neon.tech/envision?sslmode=require
   ```
3. Configure:
   ```bash
   DATABASE_URL="postgresql://…-pooler…/envision?sslmode=require"
   JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
   ```
4. Apply the schema: `psql "$DATABASE_URL" -f database/schema.sql`
5. Start the app and verify `/api/v1/health` and `psql "$DATABASE_URL" -c "\dt"`.

**Operational notes:** compute suspends after ~5 idle minutes (warm it before the event); use the pooled host because `db.py` opens a connection per request; take a `pg_dump` before the event; choose the region closest to the app.

### Pre-event checklist

- [ ] `JWT_SECRET` rotated from the development default
- [ ] Demo accounts removed or passwords changed
- [ ] HTTPS configured and camera tested on a phone
- [ ] Database warmed and backed up; restore verified
- [ ] Rate limits tuned for shared campus NAT
- [ ] `/api/v1/health` returns `ok`
- [ ] Load test and scan drills completed

## 13. MVP implementation plan

The event MVP is the smallest system that can safely run: register → QR → scan → award once → admin totals → dispute correction → audit, over HTTPS, with a tested backup.

| Phase | Goal | Effort | Status |
|---|---|---|---|
| 0 | Baseline: auth, QR, scoring, audit, rate limits, headers, health | — | ✅ Done (14 tests) |
| 1 | HTTPS reverse proxy and real client IPs | S | 🔜 Before event |
| 2 | Connection pooling, migrations, indexes, backups | M | 🔜 |
| 3 | QR/session hardening (short-lived proof, revocation) | M | 🔜 |
| 4 | Observability: structured logs, error tracking, runbook | S–M | 🔜 |
| 5 | Offline scanner queue and kill switch | M–L | 🔜 |
| 6 | k6 load test at the 800 profile + full rehearsal | M | 🔜 |
| 7 | Deferred scale steps (see chapter 14) | L | ⏸ Only on trigger |

### Phase details

**Phase 1 — HTTPS and proxy**
1. Add Caddy (or Nginx) in front of `app:8000`.
2. Set `FORWARDED_ALLOW_IPS` to the proxy network.
3. Verify camera access on a real phone and that logs show the phone IP.

**Phase 2 — Data durability**
1. Add `psycopg_pool` for PostgreSQL (max ~10 per worker), return connections on exit.
2. Report pool usage in health.
3. Adopt Alembic (SQL migrations) or numbered SQL migrations; baseline the current schema.
4. Add indexes for real paths: `participations(created_at)`, `audit_logs(actor_id, created_at)`.
5. Take a backup and restore it into a scratch database.
6. Acceptance: 50 concurrent check-ins with p95 < 500 ms; no connection exhaustion; restore works.

**Phase 3 — Session and QR hardening**
1. Decide JWT vs HttpOnly cookies; document the XSS trade-off.
2. Add refresh rotation or a revocation list for logout/disable.
3. Replace the static QR with `ticket_id.expiry.nonce.HMAC`, validated server-side.
4. Regenerate the QR before expiry; never cache past it.
5. Acceptance: a screenshot expires; a revoked session gets 401; no PII in the QR.

**Phase 4 — Observability**
1. JSON logs with request id, route, status, latency, actor id; never PII.
2. Error tracking with scrubbing.
3. Uptime check every minute; metrics for p50/p95/p99 and 4xx/5xx.
4. One-page runbook and a rehearsed rollback.
5. Acceptance: a forced exception is traceable end to end.

**Phase 5 — Event resilience**
1. IndexedDB queue with a client idempotency key per scan.
2. Ordered replay, exponential backoff with jitter, respect `Retry-After`.
3. Separate retryable from final failures; local duplicate guard.
4. Server-side kill switch (`live / paused / closed`), manual code entry, printed backup sheet.
5. Acceptance drill: airplane mode → 20 scans → reconnect → zero lost, zero double awards.

**Phase 6 — Load and rehearsal**
1. Seed 800 students, 10 games, 20K scans.
2. k6: event-start burst (200 rps), sustained (50 rps), concurrent check-in, replay, 2-hour soak.
3. Record p50/p95/p99, errors, CPU, memory, DB connections.
4. Fix the first bottleneck, rerun.
5. Go/no-go review.

**Definition of done**

- [ ] HTTPS scanning on a real phone
- [ ] 14+ tests plus new limit/health/header tests
- [ ] 800-profile load test recorded
- [ ] Concurrent double-scan: exactly one award
- [ ] Offline drill: no lost scans, no double awards
- [ ] Backup restored
- [ ] Passwords and `JWT_SECRET` rotated
- [ ] Runbook printed; rollback rehearsed
- [ ] No PII in QR, logs or responses
- [ ] Admin go/no-go sign-off

## 14. Scale foundations: 800 now, 100K later

**Principle:** keep the *seams*, don't run the *machinery*. Seams are cheap now and expensive to retrofit; machinery is added only when a measured trigger fires.

### 800-person traffic budget

| Metric | Budget |
|---|---|
| Attendees / on-site peak | 800 / ~600 |
| Concurrent browsers | ~500 |
| Sustained API | 50 req/s |
| Burst API | 200 req/s |
| In-flight requests | ~60 (Little's law) |
| Check-ins | ~2/s average, 10/s peak |
| DB queries | ~150/s peak |
| DB connections | 10 |
| Backend memory | 120–200 MB |
| Data per event | < 100 MB |
| API bandwidth | < 1 GB |
| Latency targets | p95 API < 300 ms; check-in < 500 ms |

### What changes at 100K

| Dimension | 800 | 100,000 |
|---|---|---|
| Concurrent browsers | ~500 | ~10,000+ |
| Peak API | 200 rps | 1,000–3,000 rps |
| Check-in writes | ~10/s | ~300/s |
| Data per event | < 100 MB | ~10–30 GB |
| Audit rows | ~50K | ~10M |

### Foundations kept now

Stateless API · `event_id` on owned rows · time-ordered IDs · `(event_id, created_at)` indexes · cursor pagination with max page size · idempotency keys · audit-in-transaction/outbox · worker/cache/rate-limit/object-storage interfaces · 12-factor config · health endpoints · expand/contract migrations · read/write repository split · row lock + partial unique award + ticket version · event-scoped authorization · request-id logs with no PII.

### Deliberately deferred

Kubernetes/service mesh · Kafka · microservices · database sharding · read replicas · Redis cluster · multi-region · data warehouse · event sourcing/CQRS · AI in the critical path (never).

### Growth ladder

| Stage | Shape | Cost/mo |
|---|---|---|
| **800 (now)** | 1 API, 1 Postgres, optional Redis, 10 connections | $0–7 |
| **10K** | 2–3 API instances + LB, PgBouncer, 1 Redis, worker, optional replica | ~$50–150 |
| **100K** | 10–30 autoscaled instances, primary + 2 replicas, partitioned tables, Redis cluster, queue workers, CDN | ~$500–2,000 |

### Measured triggers

| Signal | Threshold | Action |
|---|---|---|
| API p95 | > 300 ms for 15 min at < 40% CPU | Fix the slow query first |
| API CPU | > 65% sustained | Add an instance |
| DB connections | > 80% of pool | PgBouncer / fix leaks |
| DB CPU | > 70% sustained | Index review, then replica/compute |
| `participations` | > 5M rows | Partition + archive |
| `audit_logs` | > 20M rows | Archive + async pipeline |
| Client queue depth | > 100 for 10 min | Capacity or network incident |
| Redis commands | > 70% of plan | Tune cache or upgrade |

---

# Part IV — Operations

## 15. Running an 800-person event

**Profile:** 800 registered (~600–700 on site), 3–4 colleges, ~10 games, ~30 volunteers, 3–5 admins, one event day.

### Readiness timeline

**T-30 days**
- Specs approved and scope frozen.
- Full stack deployed on the free tier; first load test.
- Staging event with colleges, games and volunteer accounts.

**T-14 days**
- End-to-end rehearsal (50 test students, 5 games).
- Offline drill: airplane mode, 20 scans, reconnect, verify zero double awards.
- Backend-failure drill: stop API, queue scans, restart, replay.
- 800-profile load test recorded.

**T-7 days**
- Registration open to all 800; QR display checked on low-end Androids.
- Printed booth sheets with manual-code columns.
- Volunteer roster and credentials handed out in person.
- Full backup exported; local fallback rehearsed.

**T-1 day**
- Code and migrations frozen.
- API and DB warmed; alerts confirmed.
- Devices charged; PWA installed; camera permissions tested.
- Runbook and contact sheet printed.

**Event day**
- +30 min: open event, one test scan per booth, confirm dashboard.
- Hourly: queue depth, error rate, DB connections.
- Close: pause, export results, reconcile audit, announce winners.

### Staffing

| Role | Count | Responsibility |
|---|---|---|
| Admin lead | 1 | Event state, voids, reissues, final decisions |
| Technical on-call | 1 | Backend, DB, deploys, runbook |
| Help desk | 2 | Lost phones, registration, QR display, identity |
| Booth lead | 1 per 2–3 booths | Volunteer coordination, manual fallback |
| Volunteers | ~30 | Scan, select result, report issues |

### Drills (must pass before the event)

- [ ] Offline scan → reconnect → all sync, zero double awards
- [ ] Two phones scan the same ticket → exactly one award
- [ ] Backend restart mid-queue → queue survives, replay works
- [ ] Event pause/resume → scans refused then resumed
- [ ] Void and redo → points removed, award redone once
- [ ] Lost-phone reissue → old QR rejected, new QR works
- [ ] Local fallback switch → frontend talks to fallback
- [ ] 800-profile load test → p95 targets met

### Success criteria

- ≥ 99% of valid scans awarded correctly; **0** double awards.
- ≥ 95% of attendees registered with a working QR.
- No lost queued scan after reconnect.
- Winner available within 30 minutes of close.
- Infrastructure cost ≤ ₹1,900 (optional items only).
- No PII exposed in QR, logs or public screens.

## 16. Troubleshooting runbook

**Golden rules:** integrity beats availability (never bypass validation); keep volunteers scanning (the offline queue is the first defence); announce what you know; never deploy during an incident unless it is a tested rollback.

### Severity

| Level | Definition | Response |
|---|---|---|
| SEV-1 | No check-ins, data loss, security breach | Immediately, all hands |
| SEV-2 | Degraded scanning, admin actions failing, high latency | < 10 min |
| SEV-3 | One device/booth, cosmetic | < 30 min |
| SEV-4 | Question, non-blocking bug | Same day |

### First 60 seconds

1. Confirm scope: one phone, one booth, all booths, everything?
2. Check `/api/v1/health` and `/docs`.
3. Check Render/Neon/Upstash/Cloudflare status dashboards.
4. Tell volunteers to keep scans queued; do not clear the queue.
5. Start an incident log: time, symptom, severity, action, owner.

### Symptom → action

| Symptom | Likely cause | Immediate workaround | Permanent fix |
|---|---|---|---|
| First request hangs 30–60 s | Free backend asleep | Wait; keep-alive ping every 5 min | Warm before event; optional paid instance |
| 502/503 on all API calls | Backend crashed/restarted/OOM | Restart; volunteers keep scanning offline | Fix crash, roll back deploy |
| 504 gateway timeout | Slow query, lock wait, cold DB | Wait 30 s; pause exports | Statement timeout, index the query |
| Check-ins return 503 | DB unreachable or pool exhausted | Kill idle admin sessions; check Neon; queue scans | Pool sizing, readiness probe |
| "Event paused" | Kill switch | Admin resumes | Confirm state before opening |
| Queue count grows | Network/API down | Expected: keep scanning, reconnect, Retry now | Improve Wi-Fi, add hotspots |
| Queue stuck "retryable" | Backend down, 429, expired session | Fix backend/session; never clear queue | Backoff cap, session refresh |
| Queue shows "final failed" | Paused event, revoked ticket, wrong booth | Resolve cause, retry | Pre-event data checks |
| Camera won't open | Permission, no HTTPS, camera busy | Manual code entry; close other apps; Chrome Android | Device matrix, permission help |
| QR not recognized | Brightness, dirt, cracked screen | Brightness up, clean camera, type code | Manual fallback |
| "Already counted" unexpectedly | Earlier scan or missing void | Check scan history; void with reason if wrong | Volunteer training |
| Two volunteers both "Awarded" | Should be impossible: missing constraint or split env | Stop booth scans; reconcile; escalate SEV-1 | Verify unique index in prod |
| Everyone gets 429 | Limit too strict, NAT, attack | Raise/allowlist temporarily (logged); keep per-account | Tune limits |
| Admin can't log in | Wrong password, rate limit, secret changed | Wait; reset via owner script | Password manager, rotation |
| Login loop / no cookie | HTTP, clock skew, proxy stripping | Canonical HTTPS URL; check time | Same-origin HTTPS config |
| Deploy broke event | Bad release/migration | Roll back immediately | Expand/contract, deploy freeze |

### Diagnostics

```bash
curl -i https://APP/api/v1/health
curl -i -H "Cookie: session=..." https://APP/api/v1/auth/me

# PostgreSQL
SELECT now(), count(*) FROM pg_stat_activity;
SELECT pid, now() - query_start AS age, left(query, 120)
  FROM pg_stat_activity WHERE state = 'active' ORDER BY age DESC LIMIT 10;

# Duplicate live awards (must return 0 rows)
SELECT student_id, game_id, count(*) FROM participations
 WHERE is_valid GROUP BY 1,2 HAVING count(*) > 1;
```

### Fallback when the backend is unrecoverable

1. Run the same API on the admin laptop against a local snapshot; expose via Cloudflare Tunnel/ngrok.
2. Point the frontend to the fallback URL.
3. Volunteers keep scanning offline; queues sync when reachable.
4. Merge by idempotency key afterwards.
5. Last resort: paper register (student code, result, signature), entered later.

An unrehearsed fallback is not a fallback. Rehearse it once.

### Communication templates

- **Backend down, queue works:** "Keep scanning. Your scans are saved on this phone and will sync automatically. Do not log out or clear the browser."
- **Event paused:** "Scanning is paused by the organizer. Hold the queue."
- **Booth issue only:** "Booth X: use manual code entry. Other booths continue."
- **Data issue:** "We are reconciling scores. Do not rescan students until admin confirms."

## 17. Cost plan

| Service | Free tier | Paid trigger | Needed? |
|---|---|---|---|
| Cloudflare Pages | 500 builds/mo, unlimited bandwidth | Huge sites/build volume | No |
| Render web service | 512 MB free, 750 h/mo | $7/mo removes spin-down | Optional |
| Neon PostgreSQL | ~100 CU-h, 1 GB storage, 5 GB egress | Quota exhausted | No |
| Upstash Redis | 250 MB, 500K commands/mo | More commands | Optional |
| GitHub/Actions | Free for the project | Large private-repo minutes | No |
| k6 | Open source | None | No |
| Sentry/Grafana | Free developer tiers | Team seats/retention | No |
| Domain | Provider subdomain free | Custom branding | Optional |
| Auth | In-house | Outsourced | No |
| QR generation | Local library | None | No |

**Required software spend for 800 people: ₹0.** Recommended if budget exists: a domain (~₹900–1,300/yr) and one month of Render Starter ($7 ≈ ₹600) for the event week. **Total ceiling ~₹1,900.**

**Do not buy:** managed auth, SMS/OTP, email, AI APIs, paid QR APIs, Vercel Pro (for this use), MongoDB paid tier, paid Redis, load-testing SaaS, monitoring suites. Each is either unnecessary or already covered.

Decision rules: buy reliability, not features; never buy during the event; prefer the free tier you load-tested; no long-term subscriptions for a one-day event.

---

# Part V — Status and reference

## 18. Status and evidence

| Area | Status | Evidence |
|---|---|---|
| Research and architecture | DONE | This book |
| Backend implementation | DONE | FastAPI app, 14 tests |
| 800 capacity model | ESTIMATE | Derived from event shape |
| Load test at 800 profile | UNTESTED | k6 scenarios defined |
| Concurrent double-scan | UNTESTED | Invariant designed; test pending |
| Offline queue replay | UNTESTED | Flow defined; test pending |
| Security cases matrix | UNTESTED | 20 cases defined |
| Event-day drills | NOT RUN | Checklist in chapter 15 |
| Neon / production integration | UNTESTED | Guide written |
| Paid services needed | NONE REQUIRED | Optional domain + instance |

**Evidence rule:** a check is marked passed only when an observed result is recorded. A command exiting zero is not evidence. Untested is reported as untested.

## 19. Project structure

```text
QR-Code-Project/
├── README.md                     # this book
├── backend/
│   ├── run_server.py             # local runner (uvicorn, proxy headers)
│   ├── app/
│   │   ├── main.py               # app factory, security headers, health
│   │   ├── config.py             # env settings
│   │   ├── db.py                 # PostgreSQL + SQLite abstraction
│   │   ├── security.py           # Argon2, JWT, RBAC
│   │   ├── schemas.py            # Pydantic models
│   │   ├── services.py           # scoring, QR, leaderboard, audit
│   │   ├── cache.py              # Redis cache (in-memory fallback)
│   │   ├── rate_limit.py         # SlowAPI limiter + API middleware
│   │   ├── seed.py               # demo data
│   │   └── routers/              # auth, students, volunteers, admin
│   └── tests/                    # pytest suite (14 tests)
├── frontend/
│   ├── index.html · signup.html · student.html · volunteer.html · admin.html
│   ├── css/styles.css
│   └── js/                       # api, login, signup, student, volunteer, admin, qr
├── database/schema.sql
├── Dockerfile · docker-compose.yml
├── requirements.txt · .env.example
└── .gitignore
```

## 20. Contributing and version control

**Workflow**

1. Branch: `git checkout -b feature/short-name`.
2. Keep the style: type hints, small service functions, parameterized SQL.
3. Add tests in `backend/tests/`.
4. Run `python -m pytest -q` and `node --check frontend/js/*.js`.
5. Open a PR with: what changed, tests run, risk.

**Version control**

- `main` is deployable. Short-lived branches and PRs; merge only when tests pass.
- Tag the event build (`v1.0-event`) and deploy the tag.
- `requirements.txt` uses lower bounds; after the load test pin exact versions with `pip freeze > requirements.lock.txt`.
- Never commit `.env`, secrets or production data. Rotate `JWT_SECRET` and demo passwords before the event.

## 21. License

No license file is currently included. All rights are reserved by the project owners unless a license is added.

---

*Built for Envision 2026 · TSDC · Run at 800, build like 100,000.*
