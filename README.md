# Envision

**A QR-based inter-college event platform where every valid game result earns points for the student's college.**

Students carry a unique QR pass, volunteers scan and score them at assigned games, and admins run the whole competition from an audited dashboard. The competition is strictly **college versus college** — there is no public individual leaderboard.

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15%2B-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Tests](https://img.shields.io/badge/tests-14%20passing-2ea44f?style=flat-square)](#testing)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](Dockerfile)

---

## Table of contents

- [Why Envision](#why-envision)
- [Scoring model](#scoring-model)
- [Feature highlights](#feature-highlights)
- [Technology stack](#technology-stack)
- [Architecture](#architecture)
- [Getting started](#getting-started)
- [Environment variables](#environment-variables)
- [Demo credentials](#demo-credentials)
- [Project structure](#project-structure)
- [API overview](#api-overview)
- [Testing](#testing)
- [Security model](#security-model)
- [MVP implementation plan](#mvp-implementation-plan)
- [Known limitations & roadmap](#known-limitations--roadmap)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [License](#license)

---

## Why Envision

Running a multi-college fest on paper registers and spreadsheets causes queues, duplicate entries, arithmetic disputes and delayed results. Envision replaces that with:

- one QR pass per student, issued at registration;
- one scoped scanner per volunteer, bound to their assigned games;
- one transactional score record per student per game;
- one authoritative college leaderboard, visible only to admins.

Every participation is recorded once, attributed to a volunteer, and reversible only through an audited admin action.

## Scoring model

| Outcome | Points |
|---|---|
| Winner of a game | **10** |
| Other eligible participant | **5** |

`College Total Score = Σ valid points of all students in that college`

- A student can participate in a given game **once** (`UNIQUE(student_id, game_id)`).
- Ties are explicit: the winner endpoint returns `is_tie: true` and `tied_colleges` instead of silently picking a winner.
- Invalidated/corrected records stop counting immediately and remain in the audit trail.

## Feature highlights

### Student portal
- Self-registration with automatic QR pass generation.
- Personal QR pass rendered as a crisp SVG (ISO/IEC 18004).
- Own per-game history and points only — no totals, ranks or other students' data.

### Volunteer portal
- Only the games assigned to that volunteer.
- Camera scanner with native `BarcodeDetector` and a downscaled `jsQR` fallback.
- In-flight lock and scan cooldown to prevent duplicate reads.
- Eligibility check before submission; winner or participant result.

### Admin portal
- College competition stats and ranked college leaderboard.
- Winner / explicit tie determination.
- Individual participation records with correction and reversal.
- User and volunteer creation.
- Audit log of every sensitive action.

### Platform
- Role-based access control for `student`, `volunteer`, `admin`.
- Argon2 password hashing and HS256 JWT sessions.
- Idempotent, transactional score submission with replay protection.
- SlowAPI rate limiting with per-route limits and optional Redis storage, plus Redis caching of leaderboard/stats with automatic invalidation. Graceful in-memory fallback when Redis is absent.
- PostgreSQL in production; a thread-safe SQLite adapter for local development and tests.
- Docker Compose for a one-command stack.

## Technology stack

| Layer | Technology | Notes |
|---|---|---|
| Language | Python 3.10+ | Docker image uses 3.11 |
| API | FastAPI + Pydantic v2 | Auto-generated OpenAPI at `/docs` |
| Server | Uvicorn | `backend/run_server.py` also has an h11 fallback |
| Database | PostgreSQL 15+ | Normalized schema in `database/schema.sql` |
| Local DB / tests | SQLite (WAL, foreign keys on) | Same SQL surface via `db.py` |
| Cache / limits | Redis 7+ · SlowAPI | In-memory fallback if Redis is unavailable |
| Frontend | Vanilla HTML, CSS, JavaScript | Role-isolated pages, no build step |
| QR | SVG generation + `BarcodeDetector` / `jsQR` | Student display + volunteer scanning |
| Auth | Argon2 password hashing, HS256 JWT | 8-hour default expiry |
| Tests | pytest + httpx | 11 passing |
| Packaging | Docker, Docker Compose | Postgres + Redis + app |

## Architecture

```text
┌──────────────────────────────────────────────────────────────────┐
│  Browser:  student  ·  volunteer (camera)  ·  admin               │
│  frontend/*.html  +  css/styles.css  +  js modules                │
└───────────────────────────┬──────────────────────────────────────┘
                            │  JSON / JWT (Authorization: Bearer …)
┌───────────────────────────▼──────────────────────────────────────┐
│  FastAPI  (backend/app/main.py)                                    │
│  ├── middleware: per-IP rate limit (Redis or in-memory)            │
│  ├── routers: auth · students · volunteers · admin                 │
│  ├── security.py: Argon2 · JWT · require_student/volunteer/admin   │
│  ├── services.py: QR verify · score submit · leaderboard · audit   │
│  └── cache.py: leaderboard/stats cache · invalidation              │
└───────────────┬──────────────────────────────┬───────────────────┘
                │                              │
┌───────────────▼──────────────┐  ┌────────────▼──────────────────┐
│  PostgreSQL                  │  │  Redis                        │
│  colleges · users · games    │  │  leaderboard/stats cache      │
│  volunteer_game_assignments │  │  shared rate-limit counters   │
│  participations · audit_logs│  │  (fallback: in-memory)        │
└──────────────────────────────┘  └───────────────────────────────┘

Local/tests: the same app runs on SQLite with an in-memory cache.
```

**Data invariants enforced by the database**
- `users.email`, `users.qr_token`, `games.name`, `colleges.name/code` are unique.
- Students must have a college and a QR token (`chk_student_college`).
- `participations` is unique per `(student_id, game_id)` and per `idempotency_key`.
- `points` must match `result` (`winner = 10`, `participant = 5`).
- Foreign keys restrict deletion of students, games and volunteers that have records.

## Getting started

### Prerequisites

- Python **3.10+** (or Docker)
- PostgreSQL **15+** and Redis **7+** for the full stack (both optional for a quick local run)

### Option A — Docker Compose (full stack)

```bash
cp .env.example .env
docker compose up --build
```

- App: http://localhost:8000
- API docs: http://localhost:8000/docs
- PostgreSQL is initialized from `database/schema.sql` automatically.

### Option B — Local Python (fastest)

The app defaults to SQLite and an in-memory cache, so it runs with no external services:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt

python backend/run_server.py
# or: uvicorn backend.app.main:app --reload
```

Open http://localhost:8000. Demo data is seeded automatically when the database is empty.

To use PostgreSQL and Redis instead:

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

## Environment variables

Copy `.env.example` to `.env` and adjust:

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./envision.db` | PostgreSQL URL in production; SQLite for local/tests |
| `REDIS_URL` | `redis://localhost:6379/0` | Cache and rate-limit backend; falls back to memory |
| `JWT_SECRET` | dev secret | **Must** be a strong random value in production |
| `JWT_EXP_MINUTES` | `480` | Session lifetime |
| `CACHE_TTL_SECONDS` | `60` | Leaderboard/stat cache TTL |
| `RATE_LIMIT_REQUESTS` | `120` | Requests allowed per window per IP |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Rate-limit window |

## Demo credentials

Seeded only when the database is empty. **Change or remove these before a real event.**

| Role | Email | Password |
|---|---|---|
| Admin | `admin@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer1@envision.edu` | `Envision@2026` |
| Volunteer | `volunteer2@envision.edu` | `Envision@2026` |
| Student | `aarav@ait.edu` | `Envision@2026` |

Seeded colleges: `AIT`, `BEC`, `CRU`. Seeded games: Football, Quiz Competition, Code Sprint, Robotics Arena.

## Project structure

```text
QR-Code-Project/
├── backend/
│   ├── run_server.py              # local runner (uvicorn or h11 fallback)
│   ├── app/
│   │   ├── main.py                # app factory, middleware, static routes
│   │   ├── config.py              # env-based settings
│   │   ├── db.py                  # PostgreSQL + SQLite abstraction
│   │   ├── security.py            # Argon2, JWT, RBAC dependencies
│   │   ├── schemas.py             # Pydantic request/response models
│   │   ├── services.py            # scoring, QR verify, leaderboard, audit
│   │   ├── cache.py               # Redis cache + rate limiter (fallback)
│   │   ├── seed.py                # demo data
│   │   └── routers/               # auth, students, volunteers, admin
│   └── tests/                     # pytest suite (11 tests)
├── frontend/
│   ├── index.html · signup.html   # sign in / student registration
│   ├── student.html · volunteer.html · admin.html
│   ├── css/styles.css
│   └── js/                       # api, login, signup, student, volunteer, admin, qr
├── database/schema.sql            # normalized PostgreSQL schema
├── docs/
│   ├── API.md · DEPLOYMENT.md
│   └── planning/                 # architecture, PRD, scale, runbook documents
├── Dockerfile · docker-compose.yml
├── requirements.txt · .env.example
└── SUMMARY.MD                    # detailed implementation status
```

## API overview

Base URL: `/api/v1` · interactive docs at `/docs` · full reference in [`docs/API.md`](docs/API.md).

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/login` · `POST /auth/register` · `GET /auth/me` · `GET /auth/colleges` |
| Student | `GET /students/me` · `GET /students/me/qr` · `GET /students/me/participation` |
| Volunteer | `GET /volunteers/me/games` · `POST /qr/verify` · `POST /participation` |
| Admin | `GET /admin/dashboard` · `/colleges/scores` · `/leaderboard/colleges` · `/leaderboard/students` · `/winner` · `/games` · `/audit-logs` · `POST /admin/users` · `PATCH /admin/participation/{id}` |
| Health | `GET /api/v1/health` |

All protected endpoints require:

```http
Authorization: Bearer <access_token>
```

## Testing

```bash
python -m pytest -v
```

Current result: **14 passed** (`backend/tests/test_envision.py`), covering RBAC isolation, unassigned-game rejection, college score aggregation, duplicate and concurrent submission protection, tie handling, score correction/reversal, the QR verification workflow, personal-email registration, branding, SlowAPI 429 enforcement, health reporting and security headers.

Frontend syntax check (no build step):

```bash
node --check frontend/js/*.js
```

Tests run against SQLite and the in-memory cache by default; a run against live PostgreSQL + Redis is still on the roadmap.

## Security model

- **Authentication:** Argon2 password hashes; HS256 JWT with configurable expiry.
- **Authorization:** `require_student`, `require_volunteer`, `require_admin` dependencies; volunteers can act only on assigned games.
- **Score integrity:** one transaction per submission, `UNIQUE(student_id, game_id)`, unique idempotency key, server-computed points.
- **Audit:** participation changes, corrections and reversals are logged with actor and details.
- **Rate limiting:** SlowAPI per-IP limits (`login`/`register` 5/min, QR verify 30/min, participation 60/min, admin user creation 10/min, default API 120/min). In-memory by default; set `RATE_LIMIT_STORAGE_URI` to Redis for multiple instances.
- **Data minimization:** students never receive college totals, rankings or other students' records.

## MVP implementation plan

The phased plan is in [`docs/MVP_PLAN.md`](docs/MVP_PLAN.md): HTTPS/proxy, connection pooling and migrations, QR/session hardening, observability, offline resilience, load testing, and the deferred 100K scale steps. Each phase has ordered steps and acceptance criteria.

## Known limitations & roadmap

Documented in [`SUMMARY.MD`](SUMMARY.MD) and the planning docs:

- [ ] HTTPS / reverse proxy needed for phone-camera scanning on LAN (browsers require a secure context).
- [ ] PostgreSQL connection pooling (`psycopg_pool`/PgBouncer) for sustained concurrency.
- [ ] Rate-limit tuning for shared campus NAT IPs (or per-user buckets).
- [ ] Admin CRUD for colleges and games beyond seeding.
- [ ] Full integration run against live PostgreSQL + Redis.
- [ ] Load test and event drills before a large event.

For the 800-person capacity plan and the 100K-ready scale foundations, see [`docs/planning/`](docs/planning/).

## Documentation

- [API reference](docs/API.md)
- [Deployment guide](docs/DEPLOYMENT.md)
- [MVP implementation plan](docs/MVP_PLAN.md) - phased steps, stack decisions, acceptance criteria
- [Planning & architecture documents](docs/planning/README.md) - research blueprint, PRD, specs workbook, system design, infrastructure/load plan, runbook, scale foundations
- [Implementation summary](SUMMARY.MD)

## Contributing

1. Create a branch: `git checkout -b feature/short-name`.
2. Make the change and keep the existing style (type hints, small service functions, parameterized SQL).
3. Add or update tests in `backend/tests/`.
4. Run `python -m pytest -v` and `node --check frontend/js/*.js`.
5. Open a pull request describing the change, the tests run, and any risk.

Never commit `.env`, secrets or production data.

## License

No license file is currently included in this repository. All rights are reserved by the project owners unless a license is added.
