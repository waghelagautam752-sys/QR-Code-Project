# Envision — QR Code Event Management Platform

**A production-hardened, college-versus-college QR attendance and scoring platform built for `< 2,000` participants on `$0.00` infrastructure.**

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/Neon_PostgreSQL-SQLite_WAL-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://neon.tech/)
[![Tests](https://img.shields.io/badge/tests-83%2F83%20passing-2ea44f?style=flat-square)](#testing--verification)
[![Flood Shield](https://img.shields.io/badge/flood_bench-1600%2B_req%2Fs-E3FF05?style=flat-square)](#core-architecture--security)

> **Zero-cost, high-integrity event scoring.** Every validated scan atomically awards points to the student's college, updates the live SSE college graph, and records an immutable audit trail.

---

## Overview & Scale Target

Envision replaces paper passes and fragile spreadsheets at inter-college fests (`< 2,000` participants, multi-college, multi-game, multi-volunteer stations) using a **$0.00 infrastructure stack**:

- **Scoring Model:** Winners earn **+10 pts**, eligible participants earn **+5 pts**. Points are computed strictly server-side from game configuration (`games.winner_points`, `games.participant_points`) — never trusted from the client.
- **One Active Record per Student/Game:** Enforced by a partial unique index `UNIQUE (student_id, game_id) WHERE is_valid = TRUE`, allowing re-participation only after an audited admin reversal (`REVERSE`).
- **Ties & Disputes:** Ties are reported explicitly (`is_tie: true`, `tied_colleges`). Every adjustment (`VERIFY`, `CORRECT_SCORE`, `REVERSE`, `RESTORE`) writes an immutable row in `score_adjustments` and `audit_logs`.

---

## Core Architecture & Security

- **Backend Runtime:** Python 3.11+, FastAPI, Pydantic v2, Uvicorn in a strict layered architecture (`Routes -> Validation/Edge Shield -> Services/ACID Transactions -> DB`).
- **Dual Database Parity:**
  - **Neon.tech PostgreSQL** via `-pooler` endpoint (`sslmode=require`, `psycopg_pool` `min_size=1`, `max_size=5`, `timeout=5.0s`, `statement_timeout=5000ms`).
  - **SQLite WAL** (`PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`) for zero-config local dev and CI.
  - Idempotent schema upgrades, legacy column backfills, and immutable `BEFORE UPDATE`/`BEFORE DELETE` triggers on `audit_logs` and `score_adjustments`.
  - Typed exception mapping including `DatabasePoolTimeoutError` (`PoolTimeout`), `DuplicateRecordError`, and `ForeignKeyViolationError`.
- **Hybrid Anti-Flood Shield:**
  - Pure-ASGI outer `EdgeShieldMiddleware` (before Starlette `BaseHTTPMiddleware`) enforcing `<= 16 KB` pre-parse JSON body caps (`1 MB` on admin CSV import), LRU-bounded token buckets (20,000 IP keys), temporary auto-ban after repeated 429 strikes, and strict `TRUSTED_PROXIES` gating (`*` rejected in `prod`).
  - Route-level **SlowAPI** rate limiting with computed `Retry-After` headers.
  - **Cloudflare Turnstile + stateless SHA-256 Proof-of-Work** challenge fallback (`/api/auth/challenge`).
  - Flood benchmark verified at **1,600+ req/s** with **77% 429 absorption** and **~651 KiB peak memory delta**.
- **Authentication & Cryptography:**
  - **Argon2id** password hashing with transparent login rehash upgrades.
  - **15-minute HS256 JWT** access tokens (`alg` & `typ` strictly verified, carrying `sid` + `jti`).
  - **DB-backed revocable `sessions`** table + `HttpOnly; SameSite=Lax` refresh cookies (`envision_refresh`) with atomic rotation, reuse detection, and bounded LRU revocation cache for instant logout/deactivation.
  - **Pluggable $0 OTP** (`VerificationProvider`): Telegram Bot API, Multi-SMTP round-robin pool with daily quota & circuit breaker, and Dev/Console mock transport. Enforced in `prod` via `REQUIRE_OTP_ON_REGISTER=true`.
  - **Single-use RFC 6238 TOTP:** `verify_and_consume_totp` tracks `users.totp_last_used_step` to block replay attacks within the ±1 step window.
  - **HMAC-SHA256 Rotating QR Tokens:** `env2.<student_id>.<bucket>.<nonce>.<sig>` (30s rotation, 90s validity window) with 64-bit entropy static QR fallback (`secrets.token_hex(8)`).
- **Real-Time Live College Graph:**
  - In-memory `LiveGraphAggregator` serving cached snapshots (`/api/live/graph-snapshot`) and debounced (`2s`) Server-Sent Events (`/api/live/graph-stream`) with `15s` heartbeats, bounded subscriber queues, global cap (`250`), and configurable per-user SSE stream cap (`LIVE_SSE_MAX_PER_USER=5` outside `test`).
  - Synchronous bearer authentication offloaded via `asyncio.to_thread()` so DB checks never block the asyncio event loop.
- **Admin Control Plane & Reset Console:**
  - Immutable `audit_logs` & `score_adjustments` ledger with cursor pagination, volunteer scan counts, and persisted **Audit Mode** read-only freeze (`423 LOCKED` on non-admin mutations including `/api/volunteer/qr/verify`).
  - Atomic `Idempotency-Key` support across volunteer submissions, `PATCH /api/admin/participations/{id}`, `POST /api/admin/participations/{id}/adjust`, `POST /api/admin/users`, and `POST /api/admin/reset/execute`, plus throttled expired-key cleanup.
  - Strict adjustment state-machine (`409` on double `REVERSE`, `RESTORE` on active, `CORRECT_SCORE` on voided), cross-admin modification protection (`403`), and escaped `LIKE` search queries (`ESCAPE '\'`).
  - Secret-redacted JSON backups (`/api/admin/reset/backup` omits `password_hash`, `totp_secret`, `qr_secret`, `refresh_token_hash`) with SHA-256 verification and scoped resets (`scores_only` preserves `idempotency_keys`; `users_only`; `full_reset`).

---

## Portals & UI/UX

All portals use the **Dark Industrial Neon-Yellow (`#0E0E0D` / `#E3FF05`)** design system with zero build step (vanilla HTML/CSS/ES modules), left drawer navigation (`nav.js`), accessible `Tab`/`Shift+Tab` focus-trapped modals, inline SVGs only (no emojis), and `>= 44px` touch targets:

| Route | Role | Purpose |
|---|---|---|
| `/` | Public | Login portal with PoW/Turnstile challenge, optional Admin 2FA/TOTP input, and Audit Mode banner |
| `/home` | Authenticated | Live College Graph (SSE), KPI strip, winner/tie banner, participation velocity, and game turnout charts |
| `/signup` | Public | Student self-registration with canonical + custom ("Other") College/CC Code and Email/Telegram/Dev OTP |
| `/student` | `student` | Rotating HMAC QR pass renderer (`qr.js`, ISO/IEC 18004) and personal participation history (no leaderboard) |
| `/volunteer` | `volunteer` | Locked profile, 2-screen camera/manual QR scanner (`BarcodeDetector` + fallback), and privacy-restricted history |
| `/admin` | `admin` | Live Graph, paginated `All The Details` ledger, user/volunteer/college/CC provisioning, CSV bulk import, TOTP 2FA, Audit Mode freeze, and audit logs |
| `/reset` | `admin` | Student/Volunteer directories, secret-redacted backup download, TOTP enrollment, scoped reset (`scores_only` / `users_only` / `full_reset`), and `CONFIRM`/`DENY` modal |

---

## Project Structure

```text
QR-Code-Project/
├── README.md
├── ARCHITECTURE_RFC.md           # Forensic audit & target architecture
├── API_CONTRACT.md               # Canonical /api/* & /api/v1/* endpoint contract
├── SWARM_QA_REPORT.md            # Forensic QA & hardening findings across Waves 1–3
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── requirements.txt
├── .env.example
├── .gitignore
├── database/
│   └── schema.sql                # Normalized PostgreSQL schema + indexes + immutability triggers
├── backend/
│   ├── run_server.py             # Local Uvicorn runner with proxy-header support
│   ├── app/
│   │   ├── main.py               # FastAPI factory, lifespan wiring, middleware stack, /api/health
│   │   ├── config.py             # Validated Settings + prod fail-fast checks
│   │   ├── db.py                 # Dual Neon Postgres / SQLite WAL manager + migrations
│   │   ├── cache.py              # Optional Redis cache with bounded in-memory LRU+TTL fallback
│   │   ├── rate_limit.py         # BoundedTokenBucketShield + SlowAPI + TRUSTED_PROXIES IP resolver
│   │   ├── middleware.py         # Pure-ASGI EdgeShieldMiddleware, PoW/Turnstile, IdempotencyService
│   │   ├── security.py           # Argon2id, HS256 JWT, revocable sessions, TOTP replay guard, HMAC QR
│   │   ├── otp.py                # Telegram / Multi-SMTP / Dev OTP providers & ACID OTPService
│   │   ├── schemas.py            # Pydantic v2 request/response contracts
│   │   ├── seed.py               # Idempotent seeding & 64-bit static QR generator
│   │   ├── routers/              # auth, students, volunteers, admin, live, reset
│   │   └── services/             # admin_service, audit_service, live_graph, reset_service, volunteer_service
│   └── tests/                    # 83+ tests (test_brick1..7, test_e2e_2000_scale, bench_flood_1000rps.py)
└── frontend/
    ├── index.html · home.html · signup.html · student.html · volunteer.html · admin.html · reset.html
    ├── css/styles.css            # Dark Industrial Neon-Yellow design tokens & responsive layout
    └── js/                       # api, login, home, signup, student, volunteer, admin, reset, nav, qr
```

---

## Quick Start

### 1. Local Development (SQLite WAL — Zero External Services)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt

# Start server (auto-initializes SQLite WAL schema and seeds dev demo users)
uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` (API docs at `/docs`, health probe at `/api/health`).

### 2. Neon PostgreSQL Production / Staging

```bash
cp .env.example .env
# Edit .env with your Neon pooled URL and strong generated secrets
psql "$DATABASE_URL" -f database/schema.sql
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
```

### Environment Variables

> Use **placeholder values only** in version control. Never commit `.env` or real secrets.

| Variable | Default | Purpose |
|---|---|---|
| `ENVIRONMENT` | `dev` | `dev`, `test`, or `prod` (enables strict fail-fast checks in `prod`) |
| `DATABASE_URL` | `sqlite:///./envision.db` | Neon pooled URL (`postgresql://user:pass@ep-xxxx-pooler.region.aws.neon.tech/envision?sslmode=require`) or SQLite path |
| `REDIS_URL` | *(empty)* | Optional Redis cache URL; falls back to bounded in-memory LRU+TTL cache |
| `JWT_SECRET` | *(ephemeral in dev/test)* | Strong random secret (`>= 32 chars`, required in `prod`) |
| `QR_HMAC_SECRET` | *(ephemeral in dev/test)* | Distinct strong random secret for rotating QR tokens (`>= 32 chars`, required in `prod`) |
| `JWT_ACCESS_EXP_MINUTES` | `15` | Short-lived HS256 access token TTL in minutes |
| `REFRESH_EXP_HOURS` | `12` | `HttpOnly` refresh cookie & DB session lifetime |
| `ENVISION_ADMIN_PASSWORD` | *(dev default only)* | Root admin bootstrap password (required in `prod`) |
| `OTP_PROVIDER` | `dev` | `dev`, `telegram`, or `smtp_pool` |
| `REQUIRE_OTP_ON_REGISTER` | `false` (`true` in `prod`) | Enforces verified `otp_verification_token` on `/api/auth/register` |
| `TELEGRAM_BOT_TOKEN` | *(empty)* | Telegram Bot API token when `OTP_PROVIDER=telegram` |
| `SMTP_POOL_JSON` | `[]` | JSON array of SMTP relays with daily quotas when `OTP_PROVIDER=smtp_pool` |
| `TURNSTILE_SECRET_KEY` | *(empty)* | Optional Cloudflare Turnstile secret key (PoW fallback active otherwise) |
| `TRUSTED_PROXIES` | *(empty)* | Comma-separated proxy IPs/CIDRs (`*` rejected in `prod`) |
| `CORS_ORIGINS` | *(empty)* | Explicit allowed origins for split-origin deployments |
| `RATE_LIMIT_REQUESTS` | `120` | Default API rate limit per window |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Default API rate-limit window in seconds |
| `LIVE_SSE_MAX_PER_USER` | `5` (`None` in `test`) | Maximum concurrent SSE live graph streams per user |
| `MAX_JSON_BODY_BYTES` | `16384` | Pre-parse JSON body size cap (`16 KB`) |
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | `1` / `5` | `psycopg_pool` bounds for Neon Postgres |
| `DB_STATEMENT_TIMEOUT_MS` | `5000` | PostgreSQL statement timeout in milliseconds |

---

## Testing & Verification

```bash
# Run full backend pytest suite (83/83 passing)
python -m pytest -q

# Run hybrid anti-flood benchmark (1,600+ req/s target)
python backend/tests/bench_flood_1000rps.py

# Syntax-check all frontend ES modules
node --check frontend/js/*.js
```

---

*Built for Envision 2026 — See `ARCHITECTURE_RFC.md`, `API_CONTRACT.md`, and `SWARM_QA_REPORT.md` for full specifications.*

