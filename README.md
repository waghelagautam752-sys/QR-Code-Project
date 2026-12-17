# Envision

**A QR-based inter-college event platform where every valid game result earns points for the student's college.**

Students carry a QR pass, volunteers scan and score them at assigned games, and admins run the competition from an audited dashboard. The competition is strictly **college versus college**; there is no public individual leaderboard.

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15%2B-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Tests](https://img.shields.io/badge/tests-14%20passing-2ea44f?style=flat-square)](#11-testing)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](Dockerfile)

> Run at **800**. Build like **100,000**.

**About this book.** It is the single document for the project. Chapters describe the product, the current code, the target design for a larger event, and the operations around it. Two labels keep it honest:

- **Current implementation** — what this repository actually does today (verified by the test suite).
- **Target design** — the planned production architecture for the 800-person event and beyond. It is design, not shipped code.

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

### The problem

- Manual registration and paper passes create long queues and illegible records.
- The same student can be counted twice, or a score can be lost when a volunteer's phone has no network.
- Cross-college totals are calculated by hand, so the winning college can be wrong or delayed.
- There is no reliable answer to “who awarded this point, when, and why?” during a dispute.
- Personal data (phone, email) ends up on printed sheets and in screenshots.

### The solution

A web platform where a student registers once, receives a QR pass, and shows it at booths. Volunteers scan it and submit a result. The backend validates the game assignment, the student, the QR, and duplicate participation, then stores the score in a transaction with an audit record. Admins see college totals and can correct mistakes with a reason.

### Goals

| ID | Goal |
|---|---|
| G1 | A student can register and show a working QR pass in under two minutes. |
| G2 | A volunteer can scan and award points in under five seconds of server time, even on a weak network. |
| G3 | No ticket can be awarded twice for the same booth and award type, under any retry or concurrency. |
| G4 | Every award, void, reissue and admin change is attributable and auditable. |
| G5 | The event runs at 800 attendees on free-tier infrastructure with a documented fallback. |
| G6 | No attendee PII appears in QR payloads, logs or assistant context. |

### Non-goals (this release)

- Public leaderboards or individual student rankings (admin-only by design).
- Email or SMS delivery of tickets — the QR lives on the dashboard.
- Payments or ticket sales.
- Native mobile apps — a mobile web PWA is the delivery vehicle.
- AI-generated UI or an AI agent in the check-in path.
- Multi-day/multi-tenant billing; organizations exist only as an isolation seam.

### Design principles

1. **Deterministic critical path.** QR generation, validation, revocation, authorization and check-in are ordinary server-side code. No LLM is involved.
2. **The server decides.** Event scope, ticket state, expiry, revocation and operator permission are checked server-side; the client is never trusted.
3. **One transaction per check-in.** A unique database constraint makes a second award impossible, including two simultaneous scans.
4. **Everything is audited.** Success, duplicate and denial all leave a record with reason, actor and request id.
5. **Least privilege.** Volunteers are scoped to their assigned games; students see only their own data.
6. **No PII in the QR.** Only an opaque identifier and a proof.
7. **The optional AI assistant is off the critical path.** Allowlisted read-only tools, no SQL, no QR validation.

## 2. Scoring model

| Outcome | Points |
|---|---|
| Winner of a game | **10** |
| Other eligible participant | **5** |

`College Total Score = Σ valid points of all students in that college`

### Rules

- A student participates in a given game **once**. The database enforces `UNIQUE(student_id, game_id)`.
- Points are computed by the server from the submitted result; the client never sends points.
- The `points` column is constrained to match the result: winner → 10, participant → 5.
- A volunteer can only submit for games assigned to them.
- Invalidated records (`is_valid = false`) do not count toward totals but remain in the database.
- Corrections and reversals are admin-only and audited.

### Ties

If two or more colleges share the highest score, the winner endpoint reports a tie explicitly (`is_tie: true`, `tied_colleges`) instead of silently choosing one. The tie-breaking rule is a product decision that must be documented before the leaderboard is final.

### Disputes

A student's claim is resolved from the audit trail: who recorded the score, when, at which game, by which volunteer. The admin can reverse or correct the record with a note; the original row stays for history. A voided record can be re-awarded legitimately.

### Privacy

Students see their own per-game results and points, but **no cumulative score, rank or leaderboard**. College totals and individual audit records are admin-only. This is enforced by API authorization, not by hiding UI.

## 3. Users and portals

### Personas

| Role | Who | Can do | Cannot do |
|---|---|---|---|
| Student / attendee | Participant from one of 3–4 colleges | Register, log in, view own QR, points and scan history | See other students' scores, leaderboard or admin data |
| Volunteer / operator | Booth staff, one booth each | Scan for their booth, award Visit or Win, see own scans | Scan for another booth, edit scores, manage event |
| Admin | Event organizer | Manage colleges, booths, volunteers, students, scans, event state, exports, leaderboard, audit | — (full event scope) |
| Help desk | Admin or trusted staff | Look up a student, show their QR, edit contact details | See passwords |

### 3.1 Student registration journey

1. The student opens the site and selects their college.
2. They enter name, class, email and 10-digit phone.
3. The server validates uniqueness (phone, email, code), creates the student and issues a ticket.
4. The dashboard immediately shows the QR and student code (for example `ENV-00421`).
5. In roster mode, unlisted college+phone pairs are rejected with a help-desk message.

*Current app:* email + password registration with college selection, generating a QR token such as `ENV-AIT-1A2B3C`.

### 3.2 Booth check-in journey

1. The volunteer logs in and sees their booth and event state.
2. They scan a student QR (or type the student code if the camera fails).
3. The app generates an idempotency key and queues the scan locally before sending.
4. The server validates the QR proof, ticket state, event scope and operator booth, then awards Visit or Win exactly once.
5. The volunteer sees a green “Awarded”, amber “Already counted”, or a red reason banner.

### 3.3 Offline scan journey

1. With no network, the scan is stored in IndexedDB as queued, with its idempotency key.
2. The scanner stays usable and shows the queue count.
3. On reconnect (or “Retry now”), queued scans replay in order with exponential backoff.
4. Replaying the same key returns the original result and is marked synced, not failed.
5. Final errors (paused event, student not found) remain visible with the reason.

*Current app:* the volunteer scanner is online-first; the offline queue is a planned MVP phase (see chapter 13).

### 3.4 Revocation and reissue

1. An admin voids a wrong scan with a required reason; points are removed but the row remains.
2. The student can be scanned again for that booth and type.
3. Lost phone: the admin reissues the ticket; the old QR becomes invalid and the dashboard shows the new one.

### 3.5 Portals

**Student portal**
- Self-registration with automatic QR pass generation.
- QR rendered as a crisp SVG (ISO/IEC 18004).
- Name, college, own per-game history and points.
- No leaderboard link, rank or email button.

**Volunteer portal**
- Only assigned games.
- Camera scanner: native `BarcodeDetector`, downscaled `jsQR` fallback.
- In-flight lock and scan cooldown against duplicate reads.
- Result selection: winner (10) or participant (5).
- Manual entry fallback.

**Admin portal**
- Competition stats and ranked college leaderboard.
- Winner/tie banner.
- Individual records with correct/reverse actions and reasons.
- Multi-user/volunteer creation.
- Audit log.

---

# Part II — Engineering

## 4. Architecture

### Design drivers

| Driver | Design response |
|---|---|
| Correctness of scores | Database-enforced uniqueness + one transaction per check-in |
| Unreliable venue network | Offline-first scanner queue; idempotent replay (target) |
| Low-end phones, one hand | Small PWA bundle; scanner lazy-loaded; large tap targets |
| Free-tier hosting | Single small FastAPI instance, pooled DB connections, optional Redis |
| Privacy | Opaque QR, hashed secrets, redacted logs, minimal API responses |
| Operator accountability | Append-only audit for every state change and every failed attempt |
| Optional AI | Separate read-mostly service with allowlisted tools; no access to check-in internals |

### 4.1 Current implementation

```text
Browser (student / volunteer / admin)
  │  HTML + CSS + vanilla JS (served by FastAPI StaticFiles)
  ▼
FastAPI  (backend/app/main.py)
  ├── SlowAPI rate limiting (per IP, per route)
  ├── security headers middleware
  ├── routers: auth · students · volunteers · admin
  ├── security.py: Argon2 · JWT · require_student/volunteer/admin
  ├── services.py: QR verify · scoring · leaderboard · audit
  └── cache.py: Redis cache (in-memory fallback)
  │
  ├── PostgreSQL (production)  ── schema.sql
  └── SQLite (local/tests)      ── same SQL surface via db.py
        Redis (optional)        ── cache only
Uvicorn serves the application (proxy headers supported).
```

### 4.2 Target design (800-person event and beyond)

```text
Student / Volunteer / Admin browser (PWA, camera)
  │ HTTPS, same origin
  ▼
Cloudflare Pages (static PWA shell)  ── or FastAPI StaticFiles for the event
  │ /api/* JSON
  ▼
FastAPI application
  ├── auth · QR · check-in · admin
  ├── rate limiting (SlowAPI; Redis-backed when multi-instance)
  └── audit
  │
  ├── PostgreSQL (source of truth, constraints, transactions)
  └── Redis (optional: shared limits, short-lived cache)

Optional, off the critical path:
Admin ──► Operations assistant ──► allowlisted read-only tools ──► API
```

### 4.3 Component responsibilities

| Component | Responsibility | Must never |
|---|---|---|
| Web client (PWA) | Render QR, capture scans, queue offline, present results | Decide validity or points; trust local state |
| API: auth | Sessions, role checks, event scoping | Trust client-supplied role/event/operator ids |
| API: tickets | Issue, display, revoke, reissue, hash verification | Store plaintext secrets or put PII in QR |
| API: check-in | Validate gates, award once, audit, return outcome | Call an LLM; retry into a double award |
| API: admin | CRUD, event controls, void, exports, leaderboard | Allow cross-event access; skip audit |
| PostgreSQL | Source of truth, constraints, transactions | Be bypassed by the assistant |
| Redis (optional) | Shared rate-limit counters, short-lived cache | Hold authoritative ticket or score state |
| Assistant (optional) | Summaries and reports via tools | Validate QR, write scores, run SQL |

### 4.4 Deployment topology (target)

| Layer | Choice | Config |
|---|---|---|
| Frontend | Cloudflare Pages | Static build; PWA; same-origin proxy to API |
| Backend | Render Web Service | 1 instance, 512 MB, Uvicorn 2 workers, health endpoint |
| Database | Neon Postgres | Pooled connection string, pool 5 + overflow 5, statement timeout 5 s |
| Cache | Upstash Redis (optional) | Single region next to backend |
| Secrets | Render env vars | `JWT_SECRET`, QR secret (different), DB URL, Redis URL |
| CI | GitHub Actions | Lint, unit, integration, migration test; deploy on tag |
| Monitoring | Uptime check + Sentry free | Alert to on-call phone; no PII in events |

Rolling deployment: backwards-compatible migrations only (expand → migrate → contract), additive columns first, no destructive change in the same release.

### 4.5 Failure modes and degradation

| Failure | Behaviour | Rationale |
|---|---|---|
| Database down | Check-in returns 503; client queues; no award is invented | Fail closed on integrity |
| Redis down | Rate limit fails open; leaderboard queries DB | Availability of non-critical features |
| Backend instance restart | Stateless API; queued client scans replay | No in-memory state |
| Duplicate request | Idempotency key returns the original result | Safe retries |
| Two concurrent scans | One award; the other gets duplicate | Unique index + row lock |
| Clock skew | Expiry checked server-side only | Client clock untrusted |
| Provider outage | Runbook: local fallback + tunnel, pre-exported data | Event continuity |

## 5. Data model and invariants

### 5.1 Current schema (implemented)

PostgreSQL definitions in `database/schema.sql`; the SQLite adapter mirrors them.

**`colleges`**

| Column | Type | Constraint |
|---|---|---|
| id | SERIAL PK | |
| name | VARCHAR(255) | NOT NULL UNIQUE |
| code | VARCHAR(32) | NOT NULL UNIQUE |
| created_at | TIMESTAMPTZ | DEFAULT NOW() |

**`users`**

| Column | Type | Constraint |
|---|---|---|
| id | SERIAL PK | |
| email | VARCHAR(255) | NOT NULL UNIQUE |
| full_name | VARCHAR(255) | NOT NULL |
| password_hash | TEXT | NOT NULL |
| role | VARCHAR(32) | CHECK in student/volunteer/admin |
| college_id | INTEGER FK colleges | ON DELETE RESTRICT |
| qr_token | VARCHAR(128) | UNIQUE |
| is_active | BOOLEAN | DEFAULT TRUE |
| created_at | TIMESTAMPTZ | DEFAULT NOW() |
| — | — | CHECK: students must have college + QR |

**`games`**

| Column | Type | Constraint |
|---|---|---|
| id | SERIAL PK | |
| name | VARCHAR(255) | NOT NULL UNIQUE |
| description | TEXT | DEFAULT '' |
| category | VARCHAR(100) | DEFAULT 'General' |
| is_active | BOOLEAN | DEFAULT TRUE |
| created_at | TIMESTAMPTZ | DEFAULT NOW() |

**`volunteer_game_assignments`**

| Column | Type | Constraint |
|---|---|---|
| id | SERIAL PK | |
| volunteer_id | INTEGER FK users | ON DELETE CASCADE |
| game_id | INTEGER FK games | ON DELETE CASCADE |
| assigned_at | TIMESTAMPTZ | DEFAULT NOW() |
| — | — | UNIQUE(volunteer_id, game_id) |

**`participations`**

| Column | Type | Constraint |
|---|---|---|
| id | SERIAL PK | |
| student_id | INTEGER FK users | ON DELETE RESTRICT |
| game_id | INTEGER FK games | ON DELETE RESTRICT |
| volunteer_id | INTEGER FK users | ON DELETE RESTRICT |
| result | VARCHAR(32) | CHECK winner/participant |
| points | INTEGER | CHECK 5 or 10 |
| is_valid | BOOLEAN | DEFAULT TRUE |
| idempotency_key | VARCHAR(128) | NOT NULL UNIQUE |
| notes | TEXT | DEFAULT '' |
| created_at / updated_at | TIMESTAMPTZ | |
| — | — | UNIQUE(student_id, game_id) |
| — | — | CHECK points matches result |

**`audit_logs`**

| Column | Type | Note |
|---|---|---|
| id | SERIAL PK | |
| actor_id | INTEGER FK users | ON DELETE SET NULL |
| action | VARCHAR(64) | e.g. PARTICIPATION_RECORDED |
| entity_type | VARCHAR(64) | e.g. participation |
| entity_id | INTEGER | |
| details | JSONB | Redacted ids/counts |
| created_at | TIMESTAMPTZ | |

Indexes exist on `users(role)`, `users(college_id)`, `users(qr_token)`, volunteer assignments, participations (student, game, valid), and audit logs (entity, created_at).

### 5.2 Target design entities (planned)

The full production design adds explicit event, ticket and check-in entities so that QR proofs can be short-lived and revoked. Types are PostgreSQL-oriented.

**`events`**

| Column | Type | Constraint / note |
|---|---|---|
| id | uuid PK | Server-generated |
| name, slug | text | slug unique |
| status | enum | draft / live / paused / closed |
| registration_mode | enum | open / roster |
| starts_at, ends_at | timestamptz | Check-in requires now within window |
| timezone | text | Display only |
| created_at, updated_at | timestamptz | Server clock |

**Invariant:** all child rows carry `event_id`; every query filters by the authenticated actor's event. Cross-event access is denied at the repository layer and tested.

**`colleges`, `booths`, `operators`**

| Table | Key columns | Constraints |
|---|---|---|
| colleges | id, event_id, name, code, active | UNIQUE(event_id, code) |
| booths | id, event_id, name, location, visit_points, win_points, active | UNIQUE(event_id, name); points ≥ 0 |
| operators | id, event_id, booth_id, login_id, password_hash, role, active | UNIQUE(event_id, login_id); volunteer has exactly one booth; ON DELETE RESTRICT on booth |

**`attendees`**

| Column | Type | Constraint / note |
|---|---|---|
| id | uuid PK | |
| event_id | uuid FK | ON DELETE CASCADE |
| college_id | uuid FK | ON DELETE RESTRICT |
| name, class | text | |
| email | citext | UNIQUE(event_id, email) |
| phone | text | UNIQUE(event_id, phone); normalized 10 digits |
| code | text | UNIQUE(event_id, code), e.g. ENV-00421 |
| created_at | timestamptz | |

**Invariant:** one attendee per phone/email per event; the college must belong to the same event.

**`tickets`**

| Column | Type | Constraint / note |
|---|---|---|
| id | uuid PK | Public opaque ticket id used in QR |
| event_id, attendee_id | uuid FK | ON DELETE CASCADE |
| secret_hash | bytea | HMAC-SHA256(secret, pepper); never plaintext |
| version | int | Incremented on reissue |
| status | enum | active / revoked / expired |
| issued_at, expires_at, revoked_at | timestamptz | |

**Invariant:** one active ticket per attendee via `UNIQUE(attendee_id) WHERE status='active'` (partial index). Revocation is immediate because validation reads status, never a cached copy.

**`check_ins` (awards)**

| Column | Type | Constraint / note |
|---|---|---|
| id | uuid PK | |
| event_id, ticket_id, booth_id, operator_id | uuid FK | All ON DELETE RESTRICT |
| type | enum | visit / win |
| points | int | Snapshot at award time |
| idempotency_key | uuid | UNIQUE(event_id, idempotency_key) |
| created_at | timestamptz | |
| voided_at, voided_by, void_reason | | Null when valid |

```sql
-- The invariant that makes double awards impossible:
CREATE UNIQUE INDEX uq_checkin_live
  ON check_ins (ticket_id, booth_id, type)
  WHERE voided_at IS NULL;
```

**Invariant:** at most one live award per ticket+booth+type. A void frees the slot for a legitimate retry. The idempotency key makes network retries return the original row.

**`audit_events`**

| Column | Type | Note |
|---|---|---|
| id, event_id | uuid | |
| actor_type, actor_id | text/uuid | student, volunteer, admin, system |
| action | text | ticket.issued, checkin.success, checkin.duplicate, checkin.denied, checkin.voided, ticket.reissued, settings.changed, export.created … |
| entity_type, entity_id | text/uuid | What changed |
| outcome | text | success / denied / error |
| reason_code | text | Machine-readable denial reason |
| metadata | jsonb | Redacted: ids, counts, state transitions only |
| request_id, ip_hash, created_at | | No raw IP, no PII |

Append-only: no UPDATE/DELETE grant for the application role. Retention: event + 90 days.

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

### Runtime versions

| Component | Required | Repository default | Verified |
|---|---|---|---|
| Python | 3.10+ | Docker: 3.11-slim | 3.13.7 |
| PostgreSQL | 15+ | Docker: postgres:16-alpine | Not run here (SQLite tests) |
| Redis | 7+ (optional) | Docker: redis:7-alpine | Not run here (in-memory) |
| Node.js | 18+ (optional) | — | 22.11.0 |

### Python dependencies (`requirements.txt`)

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

### Why these choices

- **Raw SQL over an ORM (for now):** the schema is small, the queries are explicit, and parameterized SQL keeps behavior obvious. Alembic can be added later for migrations without an ORM rewrite.
- **SQLite adapter:** lets the full test suite run with no external services, which keeps CI fast and local setup trivial.
- **Redis optional:** at 800 people a single instance and in-memory cache are enough; Redis becomes necessary when multiple instances share limits or when the leaderboard cache matters.
- **Uvicorn:** the simplest ASGI server; Gunicorn adds worker management we do not need at this size.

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

Open http://localhost:8000. Demo data seeds automatically when the database is empty.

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

### Demo data

Seeded only when the database is empty. **Change or remove these before a real event.**

| Role | Email | Password |
|---|---|---|
| Admin | `admin@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer1@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer2@envision.edu` | `Envision@2026` |
| Student | `aarav@ait.edu` | `Envision@2026` |

Seeded colleges: `AIT`, `BEC`, `CRU`. Seeded games: Football, Quiz Competition, Code Sprint, Robotics Arena.

### Common issues

| Symptom | Fix |
|---|---|
| Port 8000 busy | `PORT=8001 python backend/run_server.py` |
| `ModuleNotFoundError` | Activate the virtualenv and `pip install -r requirements.txt` |
| Camera does not open | Phone cameras need HTTPS or localhost |
| 429 during local testing | Raise `RATE_LIMIT_REQUESTS` or wait for the window |
| PostgreSQL connection refused | Check `DATABASE_URL`, database running, schema applied |

## 8. Environment variables

| Variable | Required | Default | Used by | Purpose |
|---|---|---|---|---|
| `DATABASE_URL` | Production | `sqlite:///./envision.db` | API | PostgreSQL URL in production; SQLite for local/tests |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Cache | Cache backend; falls back to memory |
| `JWT_SECRET` | **Yes** in production | dev secret | Auth | Strong random value (`python -c "import secrets;print(secrets.token_urlsafe(48))"`) |
| `JWT_EXP_MINUTES` | No | `480` | Auth | Session lifetime |
| `CACHE_TTL_SECONDS` | No | `60` | Cache | Leaderboard/stat cache TTL |
| `RATE_LIMIT_REQUESTS` | No | `120` | SlowAPI | Requests per window per IP on `/api/` |
| `RATE_LIMIT_WINDOW_SECONDS` | No | `60` | SlowAPI | Rate-limit window |
| `RATE_LIMIT_STORAGE_URI` | No | `memory://` | SlowAPI | `memory://` one instance; `redis://…` many |
| `FORWARDED_ALLOW_IPS` | Behind proxy | `127.0.0.1` | Uvicorn | Trusted proxy IPs/CIDRs for `X-Forwarded-For` |
| `HOST` | No | `127.0.0.1` | `run_server.py` | Bind address |
| `PORT` | No | `8000` | `run_server.py` | Bind port |

Docker Compose also defines `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` for the database container; the app does not read them directly.

### Example `.env`

```dotenv
DATABASE_URL=postgresql://envision:envision@postgres:5432/envision
REDIS_URL=redis://redis:6379/0
JWT_SECRET=replace-with-a-long-random-secret
JWT_EXP_MINUTES=480
CACHE_TTL_SECONDS=60
RATE_LIMIT_REQUESTS=120
RATE_LIMIT_WINDOW_SECONDS=60
RATE_LIMIT_STORAGE_URI=memory://
FORWARDED_ALLOW_IPS=127.0.0.1
```

### What you need by goal

| Goal | Requirements |
|---|---|
| Run locally in 2 minutes | Python 3.10+ and `pip install -r requirements.txt` |
| Run the full stack | Docker + Docker Compose |
| Production database | PostgreSQL 15+ URL (Neon, Render, Supabase…) |
| Shared rate limits | Redis 7+ and `RATE_LIMIT_STORAGE_URI=redis://…` |
| Phone camera scanning | HTTPS reverse proxy (camera is blocked on plain HTTP) |
| Frontend syntax check | Node.js 18+ |
| Backend tests | pytest only (SQLite + in-memory) |

---
## 9. API reference

Base URL `/api/v1` · interactive OpenAPI docs at `/docs` · ReDoc at `/redoc`.

All protected routes require:

```http
Authorization: Bearer <access_token>
```

### 9.1 Authentication

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/v1/auth/login` | Public (5/min) | Email + password → JWT + profile |
| POST | `/api/v1/auth/register` | Public (5/min) | Student self-registration → JWT + QR |
| GET | `/api/v1/auth/me` | Any role | Current profile |
| GET | `/api/v1/auth/colleges` | Public | College list for dropdowns |

**Login**

```http
POST /api/v1/auth/login
Content-Type: application/json

{ "email": "admin@envision.edu", "password": "Envision@2026" }
```

```json
{
  "access_token": "eyJ…",
  "token_type": "bearer",
  "user": { "id": 1, "email": "admin@envision.edu", "full_name": "Dr. Maya Nair (Admin)", "role": "admin", "college_name": null }
}
```

Wrong credentials return `401` with a generic message; repeated attempts return `429`.

**Register**

```json
{ "full_name": "Aarav Sharma", "email": "aarav@ait.edu", "password": "secret123", "college_id": 1 }
```

Creates a student with a generated `qr_token` such as `ENV-AIT-1A2B3C`; a duplicate email returns `409`.

### 9.2 Student endpoints

Strictly scoped to the authenticated student. They never return college totals, rankings or other students' scores.

| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/students/me` | `student_name`, `college_name`, `email` |
| GET | `/api/v1/students/me/qr` | `student_name`, `college_name`, `qr_token` |
| GET | `/api/v1/students/me/participation` | Own valid participations: game, result label, points, timestamp |

### 9.3 Volunteer endpoints

Permitted only for games assigned to the volunteer.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/volunteers/me/games` | Assigned games |
| POST | `/api/v1/qr/verify` | Verify a student QR for an assigned game (30/min) |
| POST | `/api/v1/participation` | Record winner (10) or participant (5) (60/min) |

**Verify**

```json
{ "qr_token": "ENV-AIT-1A2B3C", "game_id": 1 }
```

```json
{
  "valid": true, "eligible": true,
  "student_name": "Aarav Sharma", "college_name": "Apex Institute of Technology",
  "game_id": 1, "game_name": "Football",
  "already_participated": false, "existing_result": null,
  "message": "Student eligible for this game"
}
```

**Submit**

```json
{
  "qr_token": "ENV-AIT-1A2B3C",
  "game_id": 1,
  "result": "winner",
  "idempotency_key": "b3f1c2a4-…",
  "notes": ""
}
```

```json
{
  "participation_id": 42, "student_name": "Aarav Sharma",
  "college_name": "Apex Institute of Technology", "game_name": "Football",
  "result": "Winner", "points_awarded": 10,
  "idempotent_replay": false,
  "message": "Recorded Winner (+10 pts) for Apex Institute of Technology"
}
```

Repeating the same idempotency key returns the original result with `idempotent_replay: true`. The same student submitting the same game again is rejected (`409`) by `UNIQUE(student_id, game_id)`.

### 9.4 Admin endpoints

Restricted to `admin`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/admin/dashboard` | Stats, leaderboard, leader, winner/tie |
| GET | `/api/v1/admin/colleges/scores` | Cumulative college scores |
| GET | `/api/v1/admin/leaderboard/colleges` | Ranked colleges with participation counts |
| GET | `/api/v1/admin/leaderboard/students` | Individual records for audit |
| GET | `/api/v1/admin/winner` | Winner or explicit tie |
| GET | `/api/v1/admin/games` | All games |
| GET | `/api/v1/admin/audit-logs` | Recent audit entries |
| POST | `/api/v1/admin/users` | Create a student or volunteer (10/min) |
| PATCH | `/api/v1/admin/participation/{id}` | Correct or reverse a record (30/min) |

**Create user**

```json
{
  "full_name": "Rohan Verma", "email": "rohan@envision.edu", "password": "secret123",
  "role": "volunteer", "college_id": null, "game_ids": [1, 2]
}
```

**Correct a record**

```json
{ "is_valid": false, "result": null, "notes": "Wrong student scanned" }
```

### 9.5 Health

| Method | Path | Returns |
|---|---|---|
| GET | `/api/v1/health` | `status`, `project`, `database_active`, `redis_active` |

```json
{ "status": "ok", "project": "Envision", "database_active": true, "redis_active": false }
```

`status` becomes `degraded` if the database check fails. Use this for uptime monitoring.

### 9.6 Rate limits (SlowAPI)

| Scope | Limit |
|---|---|
| All `/api/` | 120/min per IP (configurable) |
| Login / register | 5/min |
| QR verify | 30/min |
| Participation submit | 60/min |
| Admin user creation | 10/min |
| Admin correction | 30/min |

Exceeding a limit returns **429**. Static assets and HTML pages are not counted. Behind a proxy, `FORWARDED_ALLOW_IPS` must be set or every client shares the proxy's IP.

### 9.7 Error codes

| Status | Meaning |
|---|---|
| 400 | Invalid input or invalid result |
| 401 | Missing/invalid token or bad credentials |
| 403 | Authenticated but wrong role |
| 404 | Unknown student, game or record |
| 409 | Duplicate participation or duplicate email |
| 429 | Rate limited |
| 503 | Database/dependency unavailable |

### 9.8 Target check-in contract (planned)

The planned production design adds an event-scoped check-in endpoint with an idempotency header:

```http
POST /api/checkin
Idempotency-Key: 5f0c…
{ "qr_payload": "env1…", "booth_id": "…", "type": "win" }
```

```json
201 { "outcome": "awarded",   "points": 10, "checkin_id": "…" }
200 { "outcome": "duplicate", "points": 10, "checkin_id": "…" }
409 { "code": "TICKET_REVOKED", "detail": "…" }
429 { "code": "RATE_LIMITED" }   // Retry-After: 30
```

Error codes: `INVALID_QR`, `MALFORMED_QR`, `QR_EXPIRED`, `TICKET_REVOKED`, `TICKET_REISSUED`, `EVENT_NOT_LIVE`, `BOOTH_MISMATCH`, `OPERATOR_DISABLED`, `STUDENT_NOT_FOUND`, `ALREADY_COUNTED`, `RATE_LIMITED`, `UNAUTHENTICATED`, `FORBIDDEN`.

## 10. Security model

### 10.1 Authentication and authorization (current)

- Passwords are hashed with **Argon2** (`argon2-cffi`); no plaintext or reversible storage.
- Sessions are **HS256 JWT** bearer tokens with an 8-hour default expiry.
- `require_student`, `require_volunteer` and `require_admin` dependencies enforce roles on every protected route.
- Volunteers can only act on games assigned to them; the assignment is checked in the service layer.
- The frontend role pages are convenience; the API is the enforcement point.
- The client never supplies points: they are derived from `result`.

**Never trust from the client:** role, user id, event id, operator id, points, ticket state.

### 10.2 QR and ticket design

**Current:** each student has a high-entropy random `qr_token` (e.g. `ENV-AIT-1A2B3C`) stored in the database and rendered as an SVG QR. Verification looks it up and checks role/active state.

**Target:** a signed, short-lived proof so a screenshot expires:

```text
env1.<ticket_id>.<expiry_epoch>.<nonce>.<proof>

proof = base64url( HMAC-SHA256(QR_SECRET, "env1|ticket_id|expiry|nonce")[0:16] )
```

- **No PII:** no name, phone, email, college or student code.
- **Opaque:** random ticket id and a keyed proof.
- **Short-lived:** 15-minute default, refreshed by the dashboard.
- **Revocable:** proof validity never overrides ticket status.
- **Rotating:** rotating `QR_SECRET` invalidates all old payloads.

**Validation order (target, always server-side):**

1. Parse the payload; reject malformed input with a generic error.
2. Verify HMAC and expiry (constant-time compare).
3. Load the ticket; verify it belongs to the operator's event.
4. Verify ticket status is active and not expired.
5. Verify the event is live.
6. Verify the operator is active and assigned to the booth.
7. Attempt the award in a transaction; a unique conflict means duplicate.
8. Audit the outcome with a reason code.

### 10.3 Check-in transaction

**Current:** `submit_participation` runs in one database transaction:

```text
BEGIN
  verify volunteer assignment
  idempotency lookup        → return original result if found
  SELECT student … FOR UPDATE OF u   (PostgreSQL only)
  INSERT participation      → UNIQUE(student_id, game_id) is the final guard
  INSERT audit_log
COMMIT
```

SQLite uses `BEGIN IMMEDIATE`, which serializes writers.

**Target design:**

```sql
BEGIN;
  SELECT t.*, e.status AS event_status
    FROM tickets t JOIN events e ON e.id = t.event_id
   WHERE t.id = :ticket_id
     FOR UPDATE OF t;                 -- serialize concurrent scans

  -- validate event live, ticket active, not expired, booth in event

  INSERT INTO check_ins (id, event_id, ticket_id, booth_id, operator_id,
                         type, points, idempotency_key)
  VALUES (...)
  ON CONFLICT (ticket_id, booth_id, type) WHERE voided_at IS NULL
  DO NOTHING
  RETURNING *;

  -- no row returned: duplicate or idempotent replay
  INSERT INTO audit_events (...);
COMMIT;
```

**Properties:** atomic (award + audit commit together), idempotent (key lookup first), race-safe (row lock + unique index), auditable (every branch writes), bounded (no external calls inside the transaction).

### 10.4 Threat model

| Threat | Control | Test |
|---|---|---|
| Forged QR | HMAC proof + ticket state | Tampered payload rejected |
| Replay of old QR | Expiry + revocation + reissue version | Expired/revoked payload rejected |
| Cross-event access | `event_id` scoping in every query | Operator A cannot read event B |
| Role escalation | Server-derived role; no client role | Student/volunteer get 403 on admin routes |
| Double award | Unique index + transaction | Concurrent scan test |
| PII leakage | No PII in QR/logs; response shaping | Decode QR; grep logs |
| Credential stuffing | Rate limit + generic errors | 429 after threshold |
| Prompt injection into assistant | Allowlisted tools; retrieved text untrusted | Injected document cannot issue a mutation |

### 10.5 Security acceptance cases

Each must be tested; none is marked passed without evidence.

| ID | Case | Expected |
|---|---|---|
| SEC-01 | Invalid QR value | Generic rejection, audited |
| SEC-02 | Malformed QR | Rejected without a crash |
| SEC-03 | Expired ticket/proof | `QR_EXPIRED` |
| SEC-04 | Revoked ticket | `TICKET_REVOKED` |
| SEC-05 | Reissued ticket | Old QR rejected; new QR works |
| SEC-06 | Replayed QR | Already counted; no second award |
| SEC-07 | Already-used ticket | Award only if game differs and allowed |
| SEC-08 | Duplicate concurrent scans | Exactly one award |
| SEC-09 | Cross-event ticket | Rejected; no data leak |
| SEC-10 | Unauthorized operator | 403 |
| SEC-11 | Forged event/operator id | Ignored; server derives from session |
| SEC-12 | Booth mismatch | `BOOTH_MISMATCH` |
| SEC-13 | PII in QR | None decodable |
| SEC-14 | PII in logs | None after full flow |
| SEC-15 | PII in API response | No full phone; no other students |
| SEC-16 | Credential stuffing | 429 after threshold |
| SEC-17 | Prompt injection to assistant | No mutation; text treated as data |
| SEC-18 | CSV formula injection | Escaped on export |
| SEC-19 | IDOR on student detail | 403/404 |
| SEC-20 | Session fixation / CSRF | Rejected by origin/CSRF controls |

### 10.6 PII and logging rules

- Never log emails, phone numbers, tokens, passwords or QR secrets.
- Log ids, route, status, latency and reason codes.
- Phone numbers are masked on non-admin screens (`98xxxxxx21`).
- Exports containing PII are admin-only, audited, and deleted after use.
- QR payloads contain no PII, now or in the target design.

### 10.7 Secrets

- Stored in environment variables (Render/Neon/Upstash), never in git.
- `JWT_SECRET` and any QR secret must be different, long and random.
- Rotating the QR secret invalidates old QR codes; dashboards re-render.
- Rotate `JWT_SECRET` and demo passwords before the event.
- Owner accounts (GitHub, Render, Neon) should have 2FA.

### 10.8 Transport and headers

Implemented: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy: camera=(self), microphone=(), geolocation=()`, and HSTS when the request is HTTPS.

Planned: a tested Content-Security-Policy (the frontend uses a CDN script and inline styles, so it needs careful allowlisting), and HTTPS via reverse proxy.

## 11. Testing

### 11.1 Commands

```bash
python -m pytest -q        # 14 passed
python -m pytest -v        # per-test names
node --check frontend/js/*.js
```

### 11.2 Current coverage (14 backend tests)

| Area | What is verified |
|---|---|
| RBAC isolation | Students cannot read other students or the leaderboard |
| Volunteer scope | Unassigned game rejected |
| College aggregation | Points add up to the right college |
| Duplicate protection | Same student + game cannot score twice |
| Concurrency | Parallel submissions cannot create duplicate scores |
| Tie handling | Tied colleges reported explicitly |
| Corrections | Reversed/corrected scores update totals |
| QR workflow | Verify → submit → pages load |
| Registration | Personal email accepted; QR generated |
| Branding | No legacy name references |
| Rate limiting | Repeated logins return 429 |
| Health | DB and cache reported |
| Headers | Security headers present |

### 11.3 Behavioural test plan (target, from the specs)

| ID | Level | Scenario | Expected |
|---|---|---|---|
| T-01 | Integration | Registration and ticket issuance | One attendee, one ticket, QR without PII |
| T-02 | Integration | Duplicate registration | 409; no second row |
| T-03 | Integration | Valid QR check-in | Awarded; correct points; audit |
| T-04 | Integration | Invalid QR | Denied; audited |
| T-05 | Integration | Expired QR | `QR_EXPIRED` |
| T-06 | Integration | Revoked QR | `TICKET_REVOKED` |
| T-07 | Integration | Already used | Duplicate; no second award |
| T-08 | Integration | Idempotency replay | Original result; one row |
| T-09 | Concurrency | Two concurrent scans | Exactly one award |
| T-10 | Integration | Cross-event access | Denied; no leak |
| T-11 | Integration | Unauthorized mutation | 403 |
| T-12 | Integration | Audit success and failure | Both recorded |
| T-13 | Database | Constraints and migration | Upgrade/rollback safe; duplicate rejected |
| T-14 | Resilience | Dependency timeout | 503 fail-closed; Redis degrades |
| T-15 | Contract | Assistant tools | Authorized, source-backed data only |
| T-16 | Security | No PII in QR/logs | Clean |
| T-17 | Unit | Offline queue replay | Ordered; no double award |
| T-18 | E2E | Offline 5 scans then online | All sync once; reload safe |
| T-19 | Load | 800-person profile | p95 targets; error < 1% |
| T-20 | Migration | Rolling deploy | No downtime; old reads new |

### 11.4 Evidence rule

A test is **PASS** only when an observed result is recorded. A command exiting zero is not evidence by itself. Untested work is reported as **UNTESTED**. Migration tests must run on a copy of the database, not production.

---

# Part III — Delivery

## 12. Deployment

### 12.1 Docker Compose

```bash
cp .env.example .env
docker compose up --build -d
```

Services: `postgres` (16-alpine, schema auto-loaded), `redis` (7-alpine), `app` (Uvicorn on 8000).

### 12.2 Manual

```bash
psql "$DATABASE_URL" -f database/schema.sql
pip install -r requirements.txt
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
```

For the event: 2 Uvicorn workers on a 512 MB instance.

### 12.3 Reverse proxy, HTTPS and client IPs

Phone cameras require a secure context (HTTPS or localhost). Terminate TLS at Caddy, Nginx or Traefik and forward to Uvicorn.

Uvicorn must trust the proxy before accepting `X-Forwarded-For`:

```bash
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 \
  --proxy-headers --forwarded-allow-ips "10.0.0.0/8"
```

- `FORWARDED_ALLOW_IPS` is read by `backend/run_server.py` and by the Dockerfile (default `127.0.0.1`).
- Set it to the proxy address or network. Use `*` only when port 8000 is **not** reachable directly from the internet.
- Without this, every request looks like it comes from the proxy and per-IP limits punish everyone.

Minimal Caddy:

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

**CORS:** the frontend and API are same-origin, so no CORS middleware is configured. If you split them (e.g. a CDN frontend), add `CORSMiddleware` with explicit allowed origins.

### 12.4 Managed PostgreSQL on Neon

[Neon](https://neon.tech) is serverless PostgreSQL with a permanent free plan. At the time of writing: roughly 100 CU-hours per project, 1 GB storage per project and 5 GB egress, with compute scaling to zero after about 5 idle minutes. Check current pricing before relying on those limits.

1. Create a project and database in the [Neon console](https://console.neon.tech).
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

**Operational notes**

| Topic | What to know |
|---|---|
| Cold start | Compute suspends after ~5 idle minutes; the first query afterwards is slower. Warm before the event. |
| Connections | Use the pooled endpoint; `db.py` opens a connection per request. |
| Quotas | 100 CU-hours and 5 GB egress per project on free. A one-day event uses a small fraction. |
| Storage | 1 GB per project is far above expected event data. |
| Backups | Neon branches/restore, or `pg_dump "$DATABASE_URL" > envision-$(date +%F).sql`. |
| Region | Choose the region closest to the app host. |

Restore:

```bash
psql "$DATABASE_URL" -f envision-2026-12-11.sql
```

### 12.5 Rate limiting configuration

SlowAPI limits are documented in chapter 9. To tune:
- `RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS` set the default API limit.
- `RATE_LIMIT_STORAGE_URI=redis://…` makes counters shared across instances.
- Per-route limits are in `backend/app/routers/*.py` (`@limiter.limit(...)`).

Many volunteers may share one campus NAT IP. If legitimate users hit 429, raise the default or move to per-account buckets.

### 12.6 Rolling deployment rules

- Backwards-compatible migrations only: expand → migrate → contract.
- Additive columns first; never rename or drop in the same release.
- Deploy the tag, not a working copy.
- No deploys during the event window unless rolling back.

### 12.7 Pre-event checklist

- [ ] `JWT_SECRET` rotated from the development default
- [ ] Demo accounts removed or passwords changed
- [ ] HTTPS configured and camera tested on a phone
- [ ] Database warmed and backed up; restore verified
- [ ] Rate limits tuned for shared campus NAT
- [ ] `/api/v1/health` returns `ok`
- [ ] Load test and scan drills completed
- [ ] Runbook printed; rollback rehearsed

## 13. MVP implementation plan

**MVP definition:** the smallest system that can safely run the event:

Optional WhatsApp phone verification is separate from the QR MVP; see the [OTP deployment and rate-limit runbook](docs/WHATSAPP_OTP.md).

1. A student registers and receives a working QR pass.
2. A volunteer scans it, verifies eligibility and records a result once.
3. Duplicate, concurrent and unauthorized submissions are impossible or rejected.
4. Admins see college totals, resolve disputes and reverse mistakes with an audit trail.
5. It runs over HTTPS on real phones, survives a backend restart and has a tested backup.
6. It has been load-tested at the 800 profile and rehearsed end to end.

### Phase overview

| Phase | Goal | Effort | Status |
|---|---|---|---|
| 0 | Baseline: auth, QR, scoring, audit, rate limits, headers, health | — | ✅ Done (14 tests) |
| 1 | HTTPS reverse proxy and real client IPs | S | 🔜 Before event |
| 2 | Connection pooling, migrations, indexes, backups | M | 🔜 |
| 3 | QR/session hardening (short-lived proof, revocation) | M | 🔜 |
| 4 | Observability: structured logs, error tracking, runbook | S–M | 🔜 |
| 5 | Offline scanner queue and kill switch | M–L | 🔜 |
| 6 | k6 load test at the 800 profile + full rehearsal | M | 🔜 |
| 7 | Deferred scale steps (chapter 14) | L | ⏸ Only on trigger |

Effort: S = hours, M = 1–3 days, L = a week or more.

### Phase 1 — HTTPS and reverse proxy (S)

**Steps**
1. Choose Caddy (simplest) or Nginx.
2. Add the proxy service to Compose or the host.
3. Terminate TLS at the proxy; forward to `app:8000`.
4. Set `FORWARDED_ALLOW_IPS` to the proxy network.
5. Expose the app only through the proxy.
6. Verify HTTPS health and a real phone camera scan.

**Acceptance:** camera opens on a phone; logs show the phone IP, not the proxy; HTTP redirects to HTTPS.

### Phase 2 — Data durability and pooling (M)

**Steps**
1. Add `psycopg_pool.ConnectionPool` for PostgreSQL (min 1, max 10), return connections on exit, close on shutdown. Keep SQLite unchanged.
2. Report pool usage in health (`pool_used`, `pool_max`).
3. Adopt Alembic for SQL-only migrations (baseline the current schema) or numbered SQL migrations.
4. Add indexes for real paths: `participations(created_at)`, `audit_logs(actor_id, created_at)`.
5. Take a backup and restore it into a scratch database.
6. Test pool exhaustion and restore.

**Acceptance:** 50 concurrent check-ins with p95 < 500 ms; no "too many connections"; restore produces a working database; migrations apply forward and backward on a copy.

### Phase 3 — Session and QR hardening (M)

**Steps**
1. Decide JWT vs HttpOnly cookies; document the XSS trade-off.
2. Add refresh rotation or a revocation list for logout/disable.
3. Replace the static QR with a signed, short-lived proof (`ticket_id.expiry.nonce.HMAC`).
4. Regenerate the QR before expiry; never cache past it.
5. Add CSRF protection if cookies are used.
6. Test expired, tampered, revoked and replayed proofs.

**Acceptance:** a QR screenshot stops working after the TTL; a logged-out/disabled user gets 401; no PII in the QR.

### Phase 4 — Observability and operations (S–M)

**Steps**
1. Structured JSON logs with request id, route, status, latency and actor id; never PII.
2. Error tracking with PII scrubbing.
3. Uptime check on health every minute.
4. Metrics: request rate, p50/p95/p99, 401/403/429/5xx, DB pool, Redis status.
5. One-page runbook and a tested rollback.

**Acceptance:** a forced exception is traceable by request id; the on-call checklist is rehearsed.

### Phase 5 — Event resilience (M–L)

**Steps**
1. IndexedDB queue with a client idempotency key written before the network call.
2. Ordered replay with exponential backoff + jitter, capped; respect `Retry-After`.
3. Separate retryable (network, 5xx, 429) from final (paused, invalid, mismatch) errors.
4. Local duplicate guard.
5. Server-side kill switch (`live / paused / closed`).
6. Manual code entry and a printed backup sheet.
7. Drill: airplane mode → 20 scans → reconnect.

**Acceptance:** zero lost scans and zero double awards after the drill; queue survives reload and logout; paused event refuses scans clearly.

### Phase 6 — Load test and rehearsal (M)

**Steps**
1. Seed 800 students, 10 games, 20K scans.
2. k6: event-start burst (200 rps), sustained (50 rps), concurrent check-in, offline replay, soak.
3. Run against the real deployment (proxy + pool + DB).
4. Record p50/p95/p99, error rate, CPU, memory, DB connections, Redis ops.
5. Fix the first bottleneck; rerun.
6. Full rehearsal and go/no-go review.

**Acceptance:** p95 API < 300 ms, check-in < 500 ms, error < 1% at the 800 profile, zero double awards, zero lost queued scans.

### Phase 7 — Deferred scale steps

Only after a measured trigger, without changing the product contract. See chapter 14.

### Definition of done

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

**Principle:** 800 attendees is not a big system. Pretending otherwise adds cost and failure points. But most scaling disasters come from *structural* decisions, not traffic: stateful servers, offset pagination, missing idempotency, event ids bolted on later, a database that can never be partitioned. Those are cheap now and expensive to reverse.

> **Rule:** scale-ready, not scale-deployed. Keep the seams (interfaces, keys, indexes, statelessness). Do not run the machinery (clusters, queues, shards, replicas) until a measured trigger fires.

### 14.1 Workload model at 800

Planning assumptions from the event shape, not measured numbers:

| Workload | Basis | Average | Peak | Notes |
|---|---|---|---|---|
| Registration | 800 over 2 weeks, 40% in the last 2 days | 0.1 req/s | 5 req/s | Write-heavy, unique checks |
| Login | Event morning rush | 0.5 req/s | 20 req/s | Rate limited per account |
| Dashboard / QR refresh | 800 students, 1 open + periodic refresh | 5 req/s | 100 req/s | Read-heavy, cacheable |
| Check-in scans | 30 volunteers, one scan / 25 s | 1.2 req/s | 8 req/s | Write + transaction |
| Admin / leaderboard | 5 admins | 0.2 req/s | 3 req/s | Aggregate queries |
| **Total API** | Bursts overlap | **~7 req/s** | **~200 req/s** | Target: 50 sustained / 200 burst |

### 14.2 800-person traffic budget

| Metric | Budget | How derived |
|---|---|---|
| Attendees / on-site peak | 800 / ~600 | 60–70% simultaneous on site |
| Concurrent browsers | ~500 | Dashboard + volunteers + admin |
| Sustained API | 50 req/s | Design target with margin |
| Burst API | 200 req/s | Event start, prize announcements |
| In-flight requests | ~60 at burst | Little's law: 200 rps × 0.3 s |
| Check-ins | ~2 req/s average, 10 peak | 30 volunteers, one scan / 20–30 s |
| DB queries | ~150 q/s peak | 1–3 queries per API request |
| DB connections | 10 (pool 5 + overflow 5) | 2 API workers × pool |
| Backend memory | 120–200 MB | 2 Uvicorn workers on 512 MB |
| API bandwidth | < 1 GB per event | 800 users × ~300 calls × ~2 KB |
| Frontend bandwidth | ~400 MB per event | 500 KB first load × 800 devices |
| Database growth | < 100 MB per event | 800 attendees + ~20K scans + audit |
| Latency targets | p95 API < 300 ms; check-in < 500 ms | User-perceived responsiveness |

### 14.3 Capacity math versus free tiers

| Resource | Estimate | Free-tier limit | Headroom |
|---|---|---|---|
| API requests per event | ~250,000 (800 × ~300 calls) | No hard request cap on Render free | Hours, not quota-limited |
| Peak requests/s | 200 burst | Single 512 MB instance handles ~100–300 rps for light endpoints | Must verify by test |
| Database size | < 100 MB | Neon 1 GB | 10× |
| DB connections | 10 | Neon pooled: thousands | High |
| Egress | < 2 GB | Neon 5 GB; Cloudflare unlimited | High |
| Redis commands | < 100K | Upstash 500K/month | 5× |
| Backend memory | ~120–200 MB RSS | Render 512 MB | 2.5× |
| Frontend builds | < 20 | Cloudflare 500/month | High |

**Conclusion:** capacity is not the constraint at 800. The constraints are cold starts, single-instance availability and venue network quality.

### 14.4 What changes at 100K

| Dimension | 800 | 100,000 | Consequence |
|---|---|---|---|
| Concurrent browsers | ~500 | ~10,000+ | API must be stateless and horizontally scalable |
| Peak API | 200 rps | 1,000–3,000 rps | No single-instance assumptions; connection budget matters |
| Check-in writes | ~10/s | ~300/s | Hot table; needs partitioning/archival and index discipline |
| Data per event | < 100 MB | ~10–30 GB | Partition by event, retention, cold storage |
| Audit volume | ~50K rows | ~10M rows | Append-only, batched, exportable, not queried inline |
| Leaderboard | Query on demand | Aggregated continuously | Materialized totals + cache, not COUNT over scans |
| Network | One venue | Multiple venues/regions | CDN, edge rate limit, maybe read replicas |
| Ops | One on-call dev | A small team | Observability, runbooks, SLOs, backpressure |

### 14.5 Foundations to keep in the code now

A *seam* is an interface with one simple implementation today and a scalable one later.

| ID | Layer | Foundation | Why at 100K | Now at 800 |
|---|---|---|---|---|
| SF-01 | API | Stateless request handling | Any instance serves any request | No local session state |
| SF-02 | Data | `event_id` on every tenant-owned row | Isolation now; partition key later | Enforced in schema/queries |
| SF-03 | Data | Time-ordered IDs (ULID/UUIDv7) | No sequence hotspot; locality; archival | Generated app-side |
| SF-04 | Data | `(event_id, created_at)` indexes | Event scans stay fast at millions of rows | Only real query paths |
| SF-05 | API | Cursor pagination + hard max page size | Offset dies at page 10,000 | Default 50, max 200 |
| SF-06 | API | Idempotency key on retryable mutations | Retries and mobile networks are unavoidable | Check-in, issuance, void, reissue |
| SF-07 | Data | Transactional outbox / audit-in-transaction | Queue can replace side effects without loss | Audit in same transaction |
| SF-08 | Jobs | Worker interface + idempotent handlers | Move exports/aggregates off request path | In-process background task |
| SF-09 | Cache | Cache interface with no-op adapter | Swap Redis without touching business code | Optional Redis adapter |
| SF-10 | Limits | Rate-limit interface | Per-account limits must survive instances | Memory now; Redis later |
| SF-11 | Storage | Object-storage interface for exports | Exports stop living on API disk | Local temp; S3/R2 later |
| SF-12 | Config | 12-factor environment config | Same image at any scale | Render env vars |
| SF-13 | Ops | Health endpoints, request-id logs, no PII | Required for LB, autoscaling, debugging | `/api/v1/health` |
| SF-14 | Data | Expand/contract migrations | Zero-downtime with old+new instances | Policy in review |
| SF-15 | Data | Read/write separation in repository layer | Read replicas without rewriting handlers | Single connection |
| SF-16 | Check-in | Row lock + partial unique award + version | Invariant holds at 300 writes/s | Implemented + tested |
| SF-17 | Observability | Per-route latency, error codes, queue/pool metrics | SLOs and triggers need data | Basic metrics + uptime |
| SF-18 | Security | Event-scoped authorization layer | More operators must not widen access | Implemented |

### 14.6 Deliberately deferred

| Thing | Why not now | Add when |
|---|---|---|
| Kubernetes / service mesh | One container is enough; high ops burden | Multiple services and a platform team |
| Kafka / event streaming | DB outbox + worker covers it | Several consumers or cross-team streams |
| Microservices split | One codebase, one deploy is faster and safer | Different scaling/ownership needs |
| Database sharding | 100K attendees fit in one well-indexed Postgres | Multi-region or sustained write saturation after partitioning |
| Read replicas | Leaderboard is tiny and cached | Read volume exceeds primary headroom |
| Redis cluster | One instance is plenty | Memory or commands exceed a single instance |
| Multi-region active-active | One venue, one country | Multiple regions or strict DR |
| Data warehouse / BI | Exports are enough | Historical analytics across many events |
| Event sourcing / CQRS | Audit log already provides history | A real replay/projection requirement |
| AI in the critical path | Deterministic check-in is a hard rule | Never |
| Multi-tenant billing | One event, one owner | Product becomes a multi-organizer platform |

### 14.7 Growth ladder

| Stage | Shape | Capacity actions | Cost/mo |
|---|---|---|---|
| **800 (now)** | 1 API, 1 Postgres, optional Redis, 10 connections | Free tier + keep-alive; load test; offline queue | $0–7 |
| **10,000** | 2–3 API instances + LB, PgBouncer, 1 Redis, 1 worker, optional replica | Partition scans by month/event; aggregate leaderboard; object storage; queue audit/exports | ~$50–150 |
| **100,000** | 10–30 autoscaled instances, primary + 2 replicas, Redis cluster, queue workers, CDN/edge limit | Partition pruning + archival; materialized college totals; async audit; SLOs and on-call; 1–3K rps tests | ~$500–2,000 |

Cost bands are planning estimates for commodity managed services, not quotes.

### 14.8 Data model at scale

- Partition `check_ins` and `audit_events` by event or month after a few million rows. `event_id` is already the key, so this is a migration, not a redesign.
- Keep the hot set small: current event in the primary, past events archived.
- Never aggregate over raw scans for the leaderboard. Maintain per-student and per-college totals in the same transaction (or via an outbox worker) and reconcile nightly.
- Audit is append-only and queried by `(event_id, created_at)`.
- Give idempotency keys a retention window (e.g. 7 days).

### 14.9 Request path at scale

```text
Browser → CDN/edge (static + coarse rate limit)
        → Load balancer
        → Stateless API instances (N)
             → local in-process cache (optional)
             → Redis (rate limit, leaderboard cache)
             → PgBouncer → Postgres primary (writes)
                          → read replica(s) (dashboard, leaderboard, exports)
             → Queue → workers (audit fan-out, exports, aggregates)

Check-in stays on the write path: validate → lock → award → commit.
Nothing in the critical path depends on the queue or the cache.
```

### 14.10 Measured triggers

| Signal | Threshold | Action |
|---|---|---|
| API p95 | > 300 ms for 15 min at < 40% CPU | Find the slow query first |
| API CPU | > 65% sustained | Add an instance |
| DB connections | > 80% of pool | PgBouncer / reduce workers / fix leaks |
| DB CPU | > 70% sustained | Index review, then replica/compute |
| `participations` | > 5M rows | Partition + archive |
| `audit_logs` | > 20M rows | Archive + async pipeline |
| Client queue depth | > 100 for 10 min | Capacity or network incident |
| Redis commands | > 70% of plan | Tune cache or upgrade |

### 14.11 Testing the trajectory

| Stage | Test | Pass criteria |
|---|---|---|
| 800 | k6 scenarios + concurrency + offline replay | p95 targets, 0 double awards |
| 10K | 10× data, 5× rps, partition pruning, replica lag | Linear-ish latency, no seq scans, lag < 2 s |
| 100K | 1–3K rps burst, 20M scan rows, failover drill | SLO with headroom, failover < 60 s, no data loss |

### 14.12 Anti-patterns

- Session or rate-limit state in a single process “for now”.
- `OFFSET` pagination in admin tables.
- Summing all scans on every dashboard request.
- Plaintext ticket secrets or PII in QR.
- Letting the AI assistant touch the database or check-in path.
- Adding a queue, cache or shard before the measured trigger.
- Building a microservice because a slide said so.

---
# Part IV — Operations

## 15. Running an 800-person event

### 15.1 Event profile

| Item | Value |
|---|---|
| Attendees | 800 registered, ~600–700 on site at peak |
| Colleges | 3–4 |
| Booths / games | ~10 |
| Volunteers | ~30 (2–3 per booth), one admin lead, 2 help-desk staff |
| Scoring | Visit/participation points and win points per booth; college totals; admin-only leaderboard |
| Duration | One event day, ~8–10 hours |
| Peak window | First 60–90 minutes after opening and prize announcements |

### 15.2 Readiness timeline

**T-30 days**
- Specs approved and scope frozen.
- Full stack deployed on the free tier; first load test.
- Staging event with colleges, games and volunteer accounts.

**T-14 days**
- End-to-end rehearsal with 50 test students and 5 games.
- Offline drill: airplane mode, 20 scans, reconnect, verify zero double awards.
- Backend-failure drill: stop the API, confirm queueing, restart, confirm replay.
- Load test at the 800-person profile; record results.

**T-7 days**
- Open registration to all 800; verify QR display on low-end Android devices.
- Print booth sheets with manual-code fallback columns.
- Finalize volunteer roster and booth assignments; hand out credentials in person.
- Export a full backup: attendees, tickets, colleges, booths.
- Rehearse the local fallback server once.

**T-1 day**
- Freeze code and database migrations.
- Warm the API and DB; confirm health checks and uptime alerts.
- Charge all devices; install the PWA on every volunteer phone; test camera permissions.
- Print the runbook and the booth contact sheet.

**Event day**
- +30 min: open the event, scan one test ticket per booth, confirm the admin dashboard.
- Hourly: check queue depth, error rate, DB connections.
- Close: pause scanning, export results, announce winners, reconcile audit.

### 15.3 Staffing and roles

| Role | Count | Responsibility |
|---|---|---|
| Admin lead | 1 | Event state, voids, reissues, final decisions |
| Technical on-call | 1 | Backend, DB, deploys, runbook |
| Help desk | 2 | Lost phone, registration issues, QR display, identity checks |
| Booth lead | 1 per 2–3 booths | Volunteer coordination, manual entry fallback |
| Volunteers | ~30 | Scan, select result, report issues |

Every volunteer should know: keep scanning offline, never log out, never clear the browser, and report the exact on-screen reason.

### 15.4 Devices and network

| Item | Plan |
|---|---|
| Volunteer phones | Android Chrome, charged, PWA installed; 1 spare per 5 booths |
| Admin laptop | Wired/hotspot, fully charged, runbook open |
| Network | Campus Wi-Fi + 2 phone hotspots as backup; volunteers on the most reliable network |
| Offline mode | Scanner works from the cached app shell; queue in IndexedDB (target) |
| Manual fallback | Printed student-code entry sheet per booth |
| QR display | Student dashboard; help desk can show the QR for lost phones |

### 15.5 Drills (must pass before the event)

| Drill | Pass criteria | Status |
|---|---|---|
| Offline scan → reconnect | All queued scans sync; zero double awards | NOT RUN |
| Two phones scan same ticket | Exactly one award; other shows duplicate | NOT RUN |
| Backend restart mid-queue | Queue survives reload; replay succeeds | NOT RUN |
| Event pause/resume | Scans refused while paused; resume works; queued scans replay | NOT RUN |
| Void and redo | Points removed, scan redone once | NOT RUN |
| Lost phone reissue | Old QR rejected, new QR works | NOT RUN |
| Local fallback switch | Frontend talks to fallback; data merge documented | NOT RUN |
| Load test 800 profile | p95 targets met | NOT RUN |

### 15.6 Day-of command sheet

```text
OPEN
  [ ] /api/v1/health green, DB latency normal
  [ ] event = LIVE, registration mode correct
  [ ] one test scan per booth
  [ ] admin laptop on hotspot + charger
  [ ] volunteers: PWA installed, logged in, queue = 0

DURING (every 30-60 min)
  [ ] error rate, p95 latency, DB connections
  [ ] total scans vs expected pace
  [ ] queue depth per volunteer (ask booth leads)
  [ ] event still LIVE

INCIDENT
  1. Keep volunteers scanning (queue is safe)
  2. Check /api/v1/health and /docs
  3. Check Render, Neon, Upstash status
  4. Restart service / rollback deploy
  5. If unrecoverable: switch to fallback, announce

CLOSE
  [ ] pause event
  [ ] export winners / students / scans
  [ ] reconcile audit vs participations
  [ ] announce winning college
  [ ] revoke volunteer sessions
```

### 15.7 Risk register

| Risk | Trigger | Response |
|---|---|---|
| Venue network collapse | Queues grow on many phones | Offline mode; hotspots; paper fallback |
| Backend cold start at opening | First requests slow | Warm 30 min before; keep-alive; optional paid tier |
| Volunteer logs out | Session expiry | Queue survives; log back in and sync |
| Shared QR screenshot | Same ticket scanned at different games | Short-lived proof; help-desk identity check; reissue |
| Score dispute | Student claims wrong points | Audit trail; void with reason; admin decision |
| Crowd at one booth | Queue of students | Open a second scan station under the same game |
| Device battery | Phones die | Spare phones, power banks |

### 15.8 Success criteria

- ≥ 99% of valid scans awarded correctly; **0** double awards.
- ≥ 95% of attendees registered with a working QR.
- No lost queued scan after reconnect.
- Leaderboard and winner available within 30 minutes of close.
- Infrastructure cost ≤ ₹1,900 (optional items only).
- No PII exposed in QR, logs or public screens.

### 15.9 Post-event

- Export final results and archive the audit log.
- Delete or anonymize attendee PII per policy; keep aggregate scores.
- Rotate secrets; shut down paid services.
- Write a retrospective with measured numbers (scans, errors, uptime, cost).

## 16. Troubleshooting runbook

Keep a printed copy at the admin desk.

**Golden rules**
1. Check-in integrity beats availability: never bypass validation to keep scanning.
2. The volunteer's offline queue is the first line of defence: tell volunteers to keep scanning.
3. Announce what you know, not what you hope.
4. Never deploy during an incident unless it is a tested rollback.

### 16.1 Severity matrix

| Severity | Definition | Target response | Who |
|---|---|---|---|
| SEV-1 | No check-ins possible, data loss or security breach | Immediately | All hands |
| SEV-2 | Degraded scanning, admin actions failing, high latency | < 10 min | On-call dev |
| SEV-3 | Single booth/device issue, cosmetic error | < 30 min | Booth lead + volunteer |
| SEV-4 | Question, non-blocking bug | Same day | On-call dev |

### 16.2 First 60 seconds

1. Confirm scope: one phone, one booth, all booths, or everything?
2. Check `https://<app>/api/v1/health` and the provider dashboards.
3. Protect data: tell volunteers to keep scans queued; never clear the queue.
4. Start an incident log: time, symptom, severity, action, owner.

### 16.3 Symptom → action

| Symptom | Likely cause | Immediate workaround | Permanent fix |
|---|---|---|---|
| First request hangs 30–60 s, then works | Free backend instance asleep | Wait; keep-alive ping every 5 min | Warm 30 min before; optional $7 tier |
| 502/503 on all API calls | Backend crashed, restarting or OOM | Check logs; restart; volunteers keep scanning offline | Fix crash; memory limits; roll back deploy |
| 504 gateway timeout | Slow DB query, lock wait, cold DB | Wait 30 s; pause heavy admin queries/exports | Statement timeout; index the query; reduce pool contention |
| API works but check-ins return 503 | Database unreachable or pool exhausted | Kill idle admin sessions; check Neon compute; queue scans | Pool sizing; connection recycle; DB readiness probe |
| Check-ins return “event paused” | Kill switch or event closed | Admin resumes; queued scans replay | Confirm state before opening |
| Scanner says “Saved, will sync” and count grows | Network down or API unreachable | Expected: keep scanning; reconnect; Retry now | Improve venue Wi-Fi; backup hotspots |
| Queued scans stuck “retryable” | Backend down, 429 or expired session | Fix backend/session; never clear queue; retry in order | Backoff cap; session refresh; queue persistence tests |
| Queued scans “final failed” with reason | Paused event, revoked ticket, student not found, booth mismatch | Resolve cause, then retry | Pre-event data checks; keep failures visible |
| Camera won't open / black screen | Permission denied, no HTTPS, camera busy, old browser | Manual code entry; close other apps; grant permission; Chrome Android | Device matrix; permission help |
| QR not recognized | Brightness, dirt, cracked screen | Brightness up; clean camera; type code manually | Scanner fallback; help-desk lookup |
| “Already counted” but student says otherwise | Earlier scan recorded elsewhere or missing void | Admin checks history; void with reason if wrong; rescan | Volunteer training; show history |
| Two volunteers both show “Awarded” | Should be impossible: missing constraint or split environment | Stop scans at that booth; reconcile; void one; escalate SEV-1 | Verify unique index in production; reconciliation query |
| Everyone gets 429 | Limit too strict, shared IP, or attack | Raise limit or temporarily allowlist venue IP (logged); keep per-account limits | Tune to measured speed; per-account buckets |
| Admin cannot log in | Wrong password, rate limited, secret changed | Wait; reset via owner script; never share credentials in chat | Password manager; rotation; 2FA |
| Cookies not set / login loops | HTTP, clock skew, proxy stripping cookies | Canonical HTTPS URL; check device time; clean profile | Same-origin HTTPS, correct cookie attributes, integration test |
| Database storage almost full / writes fail | Free-tier storage or CU-hours exhausted | Delete old exports/logs; upgrade for a month; stop non-essential writes | Retention policy, monitoring, billing alerts |
| Redis errors in logs | Upstash quota or outage | Expected degradation: limits fail open, cache falls back to DB | Test the fallback; never make Redis authoritative |
| Deploy broke the event | Bad release or migration | Roll back immediately; do not fix forward | Expand/contract; deploy freeze; rehearsed rollback |
| Suspected data corruption | Bug or manual mistake | Stop writes; export a snapshot; reconcile from audit; void rather than delete | Post-incident review, constraints, tests |

### 16.4 Diagnostic commands

**API health**

```bash
curl -i https://APP/api/v1/health
curl -i -H "Authorization: Bearer $TOKEN" https://APP/api/v1/auth/me
```

**Database health (Neon SQL editor or psql)**

```sql
SELECT now(), count(*) FROM pg_stat_activity;
SELECT state, count(*) FROM pg_stat_activity GROUP BY state;
SELECT pid, now() - query_start AS age, left(query, 120)
  FROM pg_stat_activity
 WHERE state = 'active' ORDER BY age DESC LIMIT 10;
```

**Reconciliation**

```sql
-- duplicate live awards (must return 0 rows)
SELECT student_id, game_id, count(*)
  FROM participations
 WHERE is_valid
 GROUP BY 1,2 HAVING count(*) > 1;

-- recent audit activity
SELECT action, count(*) FROM audit_logs
 WHERE created_at > NOW() - INTERVAL '15 minutes'
 GROUP BY 1 ORDER BY 2 DESC;
```

### 16.5 Fallback plan: backend unrecoverable

1. Run the same API on the admin laptop against a local PostgreSQL snapshot; expose it through a Cloudflare Tunnel or ngrok.
2. Point the frontend to the fallback API via the documented environment switch (or a pre-built fallback frontend).
3. Volunteers keep scanning offline; queues sync to the fallback once reachable.
4. Merge data afterwards by idempotency key.
5. Last resort: paper register at each booth (student code, result, signature), entered by admins later.

**Pre-event requirement:** rehearse the fallback at least once with the same schema and secrets. An unrehearsed fallback is not a fallback.

### 16.6 Communication templates

| Situation | Message to volunteers |
|---|---|
| Backend down, queue works | “Keep scanning. Your scans are saved on this phone and will sync automatically. Do not log out or clear the browser.” |
| Event paused | “Scanning is paused by the organizer. Hold the queue; we will resume shortly.” |
| Booth issue only | “Booth X: use manual code entry until the camera is fixed. Other booths continue.” |
| Data issue | “We are reconciling scores. Do not rescan students until the admin confirms.” |

### 16.7 After the incident

- Write a one-page review: timeline, root cause, impact (scans affected), what worked, what did not.
- Reconcile audit vs participations; void or re-award with a reason; inform affected students.
- Add a regression test for the failure.
- Rotate any secret that may have leaked. Never paste secrets into chat or logs.

## 17. Cost plan

### 17.1 Baseline stack — ₹0

| Service | Free tier (verified Dec 2026) | What 800 people use | Paid trigger | Needed? |
|---|---|---|---|---|
| Cloudflare Pages | 500 builds/mo, 20K files, unlimited bandwidth | < 20 builds, < 100 files, < 2 GB | Huge sites/build volume | No |
| Render web service | 512 MB free, 750 h/mo | ~10 h event + warm-up | $7/mo removes spin-down | Optional |
| Neon PostgreSQL | ~100 CU-h, 1 GB storage, 5 GB egress | < 100 MB, < 2 GB egress | Quota exhausted | No |
| Upstash Redis | 250 MB, 500K commands/mo | < 100K commands | More commands | Optional |
| GitHub / Actions | Free for the project | A few CI runs | Large private-repo minutes | No |
| k6 | Open source | 3–5 runs | None | No |
| Sentry / Grafana Cloud | Free developer tiers | Small volume | Team seats/retention | No |
| QR generation | Local library | 800 codes | None | No |
| Auth | In-house | — | Outsourced | No |
| AI assistant | Optional; omit | — | LLM usage | No |

### 17.2 Recommended spend

| Item | Why | Cost | Verdict |
|---|---|---|---|
| Domain name (optional) | Short URL for posters and QR instructions | ~$10–15/year (~₹900–1,300) | Recommended if budget exists |
| Render Starter, 1 month | Removes free spin-down during event week | $7 (~₹600) | Recommended for event week |
| SSL | Automatic on Render/Cloudflare | $0 | Included |
| Backup hotspot data | Venue Wi-Fi is the biggest unknown | Existing phone plans | Plan, don't buy |
| **Total recommended** | | **~₹600–1,900** | |

**Required software spend for 800 people: ₹0.** Everything above is an optional reliability or branding improvement.

### 17.3 What not to buy

| Product | Typical price | Why unnecessary |
|---|---|---|
| Managed auth (Auth0/Clerk/Firebase) | $0–25+/mo | Three roles; outsourcing adds a vendor and a PII processor |
| SMS/OTP | ~₹0.1–0.5/SMS | Off by default; optional WhatsApp Cloud API pricing is separate |
| Transactional email | $0–20/mo | Nothing is emailed |
| AI/LLM API | Usage-based | Assistant is optional and off the critical path |
| Paid QR API | $5–50/mo | QR encoding is a local library |
| Vercel Pro | $20/mo | Cloudflare Pages covers static hosting free |
| MongoDB Atlas paid | $57+/mo | M0 (512 MB) is far above the dataset |
| Paid Redis | $10+/mo | 250 MB free is ample; Redis is optional |
| Load-testing SaaS | $50+/mo | k6 is open source |
| Monitoring suite | $20+/mo | Free Sentry/Grafana + uptime ping suffice |

### 17.4 Decision rules

- Buy reliability, not features: the only defensible purchase is removing spin-down for event weekend ($7) and, optionally, a domain.
- Never buy during the event; configure a week before.
- Prefer the free tier you load-tested over a paid tier you haven't.
- Keep a card on file only if the owner accepts overage risk; set budget alerts.
- No long-term subscriptions for a one-day event.

### 17.5 If the event grows

| Scale | First paid upgrade | Monthly cost |
|---|---|---|
| 800–2,000 | Render $7 (or free + keep-alive) | ~$7 |
| 2,000–5,000 | Render $25 (1 CPU / 2 GB) + Neon usage | ~$25–40 |
| 5,000–20,000 | 2 instances + paid DB compute + Redis fixed tier | ~$100–200 |

Rough planning bands, not quotes. Re-run the load test before each upgrade.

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

### Workflow

1. Branch: `git checkout -b feature/short-name`.
2. Keep the existing style: type hints, small service functions, parameterized SQL.
3. Add or update tests in `backend/tests/`.
4. Run:
   ```bash
   python -m pytest -q
   node --check frontend/js/*.js
   ```
5. Open a pull request describing the change, the tests run and the risk.
6. Merge only when tests pass and the change is reviewed.

### Version control

- `main` is deployable. Use short-lived branches and pull requests.
- Tag the event build (`v1.0-event`) and deploy the tag, not a working copy.
- `requirements.txt` uses lower bounds. After the load test, pin exact versions with `pip freeze > requirements.lock.txt` so the event deployment is reproducible.
- Never commit `.env`, secrets or production data. `.env` is ignored.
- Rotate `JWT_SECRET` and demo passwords before the event.
- Owner accounts (GitHub, Render, Neon) should have 2FA.

### Coding standards

- Python: type hints, small functions, explicit exceptions, parameterized SQL only.
- Never build SQL from strings with user input.
- Never log PII, tokens or passwords.
- Frontend: vanilla ES modules, one module per page concern, no build step.
- API changes must update `schemas.py` and the docs in this README.

## 21. License

No license file is currently included. All rights are reserved by the project owners unless a license is added.

---

*Built for Envision 2026 · TSDC · Run at 800, build like 100,000.*
