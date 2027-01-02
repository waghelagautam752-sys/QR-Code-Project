# Envision Arena 2027 — Technical Architecture Guide

> A deep-dive technical architecture document written so that **a beginner can understand every piece** and **an experienced developer can verify the design**.

---

## 1. High-Level System Architecture

Envision Arena 2027 is a **single-origin full-stack web application** serving a zero-framework vanilla frontend from **Vercel Edge CDN** (`sin1`) and proxying API traffic (`/api/:path*`) to a **FastAPI** backend hosted on **Render** (`https://qr-code-project-wxr3.onrender.com/api/:path*`), backed by **Neon PostgreSQL** (production) or **SQLite WAL** (local development/tests).

Because both the frontend (HTML/CSS/JS) and backend (FastAPI APIs) are served from the **same domain** (`https://qr-code-project-sable.vercel.app`), browsers never have cross-domain CORS issues and requests go straight through one edge layer.

```mermaid
flowchart LR
    subgraph Clients["Clients (Phones & Laptops)"]
        S["Student Browser<br/>(/signup, /student)"]
        V["Volunteer Browser<br/>(/volunteer + Camera)"]
        A["Admin Browser<br/>(/admin)"]
    end

    subgraph Vercel["Vercel Platform (Region: sin1)"]
        CDN["Static Edge CDN<br/>(public/*.html, /static/*)"]
        RW["Edge Rewrite Rule<br/>(/api/:path* -> onrender.com)"]
    end

    subgraph Render["Render Web Service (Backend API)"]
        PY["FastAPI (Dockerfile / uvicorn)<br/>qr-code-project-wxr3.onrender.com"]
    end

    subgraph Data["Persistence Layer"]
        PG[("Neon PostgreSQL<br/>(Production DB)")]
        SQL[("SQLite WAL<br/>(Local Dev/Tests)")]
        MEM["In-Memory L1 Cache<br/>(+ Optional Redis)"]
    end

    S & V & A -->|"Static HTML/CSS/JS"| CDN
    S & V & A -->|"JSON API (/api/v1/*)"| RW
    RW -->|"Proxied HTTPS"| PY
    PY -->|"Pooled SSL (psycopg3)"| PG
    PY -.->|"Local only"| SQL
    PY -->|"Fast reads & rate limits"| MEM
```

### Key Architectural Choices

- **Zero-framework Vanilla Frontend:** Pure HTML5, CSS3, and ES Modules (`frontend/js/*.js`). No React/Next.js bundle overhead means tiny payloads and instant opening on mid-range phones.
- **FastAPI (ASGI) Backend:** Clean layered separation — **Routers** (HTTP handling) → **Services** (business rules & ACID transactions) → **Database wrapper** (`db.py`, supporting both PostgreSQL and SQLite).
- **Single Source of Truth for Scores:** College points are **never stored or calculated in the browser**. They are always computed by SQL `SUM(points)` over valid rows in `participations` joined with `users` and `colleges`.

---

## 2. Repository & Module Architecture

```text
envision-dev/
├── frontend/                     # Source UI (HTML, CSS, ES modules)
│   ├── index.html                # Login / Home page
│   ├── signup.html               # Student onboarding (with "Other" college option)
│   ├── student.html              # Permanent Participant QR pass + download
│   ├── volunteer.html            # Camera/Photo QR scanner + +5/+10 scoring form
│   ├── admin.html                # 5-tab control panel (Home, College, Volunteer, Games, Reset)
│   ├── css/                      # Design & mobile-first performance stylesheets
│   ├── js/
│   │   ├── api.js                # Shared fetch client, JWT session storage, PoW solver
│   │   ├── login.js              # PoW-protected login + role-based redirect
│   │   ├── signup.js             # College dropdown loader + PoW-protected registration
│   │   ├── student.js            # Loads rotating env2. QR + auto-refresh + PNG exporter
│   │   ├── qr.js                 # ISO/IEC 18004 SVG QR renderer (qrcode-generator)
│   │   ├── volunteer.js          # BarcodeDetector / jsQR scanner + verify + submit
│   │   └── admin.js              # Dashboard (uncached admin colleges, serverless_polling guards), CRUD, audit log
│   └── vendor/jsqr.min.js        # Local vendored jsQR bundle (no CDN dependency)
├── public/                       # Build artifact served by Vercel Edge CDN
├── scripts/sync-public.mjs       # Zero-dependency Node build script (content-hashed URLs)
├── backend/app/
│   ├── main.py                   # FastAPI factory, lifespan, middleware stack, route mounting
│   ├── config.py                 # Env-driven Settings dataclass + fail-fast secret checks
│   ├── db.py                     # Thread-safe psycopg3 pool (Postgres) & SQLite WAL adapter
│   ├── schemas.py                # Strict Pydantic v2 request/response validation models
│   ├── security.py               # Argon2id hashing, HS256 JWT, DB-backed sessions, RBAC
│   ├── middleware.py             # EdgeShieldMiddleware, error handlers, PoW ChallengeService
│   ├── rate_limit.py             # BoundedTokenBucketShield (IP/route rate limiting)
│   ├── cache.py                  # L1 memory cache + optional Redis L2 cache
│   ├── seed.py                   # Idempotent demo seeding (Admin, Volunteer, Student)
│   ├── routers/
│   │   ├── auth.py               # /challenge, /register, /login, /logout, /refresh, /me, /colleges
│   │   ├── students.py           # /me, /me/qr, /me/participation
│   │   ├── volunteers.py         # /volunteer/games, /qr/verify, /participation
│   │   ├── admin.py              # /dashboard, /colleges, /games, /users, /audit-logs
│   │   ├── live.py               # /live/graph-snapshot, /live/graph-stream
│   │   └── reset.py              # /admin/reset/* safe reset pipeline
│   └── services/
│       ├── qr_service.py         # Permanent unique QR issuance & verification
│       ├── volunteer_service.py  # Eligibility checks, duplicate guard, ACID scoring tx
│       ├── audit_service.py      # Structured audit event writer
│       ├── live_graph.py         # Aggregated leaderboard snapshot broadcaster
│       ├── admin_service.py      # Admin CRUD & dashboard aggregations
│       └── reset_service.py      # Safe scoped reset & snapshot backup logic
│   ├── engine/                   # fast_json, http_engine, metrics, session_store, telemetry_engine, timing
│   └── otp.py                    # OTP generation/verification service
├── database/schema.sql           # PostgreSQL DDL, indexes, CHECK & immutability triggers
└── vercel.json                   # Build command, sin1 region, CSP & security headers
```

---

## 3. Request Lifecycle & Middleware Pipeline

Every API request travels through **4 outer-to-inner middleware layers** before reaching a route handler:

```mermaid
flowchart TD
    REQ["Incoming HTTP Request"] --> M1["1. EdgeShieldMiddleware<br/>(X-Request-Id, 16KB body cap, runtime app.state.shield, TRUSTED_PROXIES, security headers)"]
    M1 --> M2["2. HttpPerformanceEngineMiddleware<br/>(Measures DB / password / serialization timings)"]
    M2 --> M3["3. APIRateLimitMiddleware<br/>(Token-bucket rate limit per IP/route; protects APIs)"]
    M3 --> M4["4. CORSMiddleware<br/>(Strict origin/method/header allowlist)"]
    M4 --> R["FastAPI Router<br/>(Pydantic StrictSchema validation + RBAC dependency)"]
    R --> SVC["Service Layer<br/>(Business rules & ACID DB transaction)"]
    SVC --> DB[("PostgreSQL / SQLite")]
    DB --> RES["FastJSONResponse (orjson)<br/>(Standardized error/success JSON)"]
```

**Beginner explanation:** Think of middleware like **airport security checkpoints**. Before a request can talk to the database, it gets a tracking badge (`X-Request-Id`), has its bag size checked (`max_json_body_bytes = 16KB`), gets checked for spamming (`rate_limit`), and shows its boarding pass (JWT token + role check).

---

## 4. Database Schema & ER Diagram

All data integrity is enforced directly inside **PostgreSQL** (`database/schema.sql`) using `PRIMARY KEY`, `FOREIGN KEY`, `UNIQUE`, and `CHECK` constraints — so even a buggy client cannot corrupt the scoreboard.

```mermaid
erDiagram
    colleges ||--o{ users : "has students"
    users ||--o{ sessions : "owns"
    users ||--o{ volunteer_game_assignments : "assigned to"
    games ||--o{ volunteer_game_assignments : "staffed by"
    users ||--o{ participations : "student_id"
    users ||--o{ participations : "volunteer_id"
    games ||--o{ participations : "game_id"
    users ||--o{ qr_scan_events : "scanned / scanner"
    users ||--o{ audit_logs : "actor_id"

    colleges {
        int id PK
        varchar name UK
        varchar code UK
        varchar cc_code
        boolean is_custom
        boolean approved
        timestamptz created_at
    }

    users {
        int id PK
        varchar email UK
        varchar full_name
        text phone "Optional student phone"
        text password_hash "Argon2id"
        varchar role "student | volunteer | admin"
        int college_id FK
        varchar custom_college_name
        varchar static_qr_code UK "Optional fallback QR"
        text qr_secret
        boolean is_active
        timestamptz created_at
    }

    games {
        int id PK
        varchar name UK
        varchar category
        text description
        int winner_points "default 10"
        int participant_points "default 5"
        boolean is_active
    }

    volunteer_game_assignments {
        int id PK
        int volunteer_id FK
        int game_id FK
        timestamptz assigned_at
    }

    participations {
        int id PK
        int student_id FK
        int game_id FK
        int volunteer_id FK
        varchar result "winner | participant"
        int points "CHECK (points >= 0)"
        boolean is_valid
        varchar idempotency_key UK
        text notes
        timestamptz created_at
    }

    qr_scan_events {
        int id PK
        int student_id FK
        int volunteer_id FK
        int game_id FK
        varchar outcome
        timestamptz created_at
    }

    audit_logs {
        int id PK
        varchar request_id
        int actor_id FK
        varchar actor_role
        varchar action
        varchar entity_type
        varchar entity_id
        varchar outcome
        jsonb details
        timestamptz created_at
    }
```

### Important Database Safeguards
- **`users.static_qr_code` is `UNIQUE`:** PostgreSQL physically refuses to store two students with the same fallback QR code, while `users.phone` is persisted on signup via idempotent schema migration.
- **Deadlock-Safe Startup & Clean Pool Shutdown (`db.py`):** Schema initialization avoids Postgres `AccessExclusiveLock` deadlocks on startup and closes connection pools cleanly on failure.
- **`participations.idempotency_key` is `UNIQUE`:** If a volunteer double-taps *Submit* on a slow network, the second request safely replays the first result instead of double-awarding points.
- **Immutability Trigger on `audit_logs`:** `prevent_immutable_table_mutation()` blocks `UPDATE` and `DELETE` on `audit_logs`, creating a tamper-evident history of admin and event actions.
- **PostgreSQL + SQLite Dual Adapter (`db.py`):** SQL queries use `?` placeholders; `db.py` transparently converts them to `%s` for PostgreSQL (`psycopg3` connection pool) and maps DB errors into typed Python exceptions (`DuplicateRecordError`, `IntegrityConstraintError`).

---

## 5. Authentication & Authorization (RBAC)

1. **Proof-of-Work (PoW) Anti-Bot Challenge:**
   - Before calling `/api/v1/auth/login` or `/api/v1/auth/register`, the browser calls `GET /api/v1/auth/challenge`.
   - The server returns a signed prefix + difficulty (e.g., leading zero bits).
   - `solvePowChallenge()` in `frontend/js/api.js` uses `crypto.subtle.digest("SHA-256", ...)` to find a valid `nonce` in a few milliseconds.
   - The server verifies the HMAC signature + nonce in `ChallengeService.verify_turnstile_or_pow()`.
2. **Password Hashing:**
   - Passwords are hashed using **Argon2id** (`argon2-cffi`), a modern memory-hard algorithm resistant to GPU cracking.
3. **JWT + Revocable DB Sessions:**
   - On login/register, the backend creates a row in `sessions` and returns a signed HS256 **JWT access token** containing `sub` (user ID), `role`, and `sid` (session ID).
   - Every protected endpoint verifies both the JWT signature **and** that the user/session is still active.
4. **Role-Based Access Control (RBAC):**
   - `require_student` → only `role == "student"`
   - `require_volunteer` → only `role == "volunteer"` (plus game-assignment check!)
   - `require_admin` → only `role == "admin"`
5. **Registration Modes:**
   - Students register with `full_name`, `email`, optional `phone`, `password` (min 8 chars), and either an existing `college_id` (e.g., *TSDC*) or `custom_college_name` (when choosing **"Other"**).
   - `REQUIRE_OTP_ON_REGISTER` defaults to `false` in dev/test and `true` in `prod` (configurable via env var).

---

## 6. Rotating `env2.` QR Pass Architecture

Each student receives a **time-rotating HMAC-SHA256 QR token** (`env2.<student_id>.<bucket>.<nonce>.<sig>`) signed with `QR_HMAC_SECRET` + the student's per-user `qr_secret` (rotating every `QR_ROTATION_SECONDS=30` with a `QR_WINDOW_BUCKETS=3` acceptance window). A static fallback (`users.static_qr_code`) is strictly config-gated via `ALLOW_STATIC_QR_FALLBACK` (default `false`).

```mermaid
sequenceDiagram
    actor Student
    participant UI as student.html / student.js
    participant API as FastAPI (/api/v1/students/me/qr)
    participant DB as Neon PostgreSQL
    actor Volunteer
    participant VUI as volunteer.html / volunteer.js
    participant VAPI as FastAPI (/qr/verify & /participation)

    Student->>UI: Opens /student
    UI->>API: GET /api/v1/students/me/qr (Bearer JWT)
    API->>DB: Load student qr_secret & sign rotating env2. token
    DB-->>API: Student identity + qr_secret
    API-->>UI: { student_name, college_name, qr_token: "env2...", refresh_after_s: 30 }
    UI->>Student: Renders crisp SVG QR (auto-refreshes before expiry + PNG export)

    Note over Student,Volunteer: At any game stall

    Volunteer->>VUI: Scans live student QR (BarcodeDetector / jsQR)
    VUI->>VAPI: POST /api/v1/qr/verify { qr_token, game_id }
    VAPI->>DB: Verify HMAC signature + time bucket -> load student row
    VAPI->>DB: Verify volunteer is assigned to game_id & no duplicate participation
    VAPI-->>VUI: { valid: true, eligible: true, student_name, college_name }

    Volunteer->>VUI: Selects Participant (+5) or Winner (+10) & clicks Submit
    VUI->>VAPI: POST /api/v1/participation { qr_token, game_id, result, idempotency_key }
    VAPI->>DB: BEGIN TX -> Lock student row -> Check duplicate -> INSERT participation (+5 or +10) -> Write audit_log -> COMMIT
    VAPI-->>VUI: 200 OK ("Recorded winner (+10 pts) for TSDC")
```

### Why the points ALWAYS go to the right college
1. When the volunteer submits a score, the frontend sends **only** `qr_token`, `game_id`, `result`, and `idempotency_key` — **never** a `college_id` or `points` number.
2. The backend cryptographically verifies the rotating `env2.` HMAC-SHA256 signature and time window (or config-gated static fallback) and loads the verified student row from PostgreSQL.
3. The student's `college_id` (or `custom_college_name`) is read from that verified `users` row.
4. The points (`10` for `winner`, `5` for `participant`) are read authoritatively from `games.winner_points` / `games.participant_points` on the server.
5. The **Admin College Leaderboard** calculates each college's score directly from:
   ```sql
   SELECT c.id, c.name, COALESCE(SUM(p.points), 0) AS total_points
   FROM colleges c
   LEFT JOIN users u ON u.college_id = c.id AND u.role = 'student'
   LEFT JOIN participations p ON p.student_id = u.id AND p.is_valid = TRUE
   GROUP BY c.id, c.name
   ORDER BY total_points DESC;
   ```
   Because it is derived from relational foreign keys (`participation -> student -> college`), points **cannot** be credited to the wrong college or tampered with from the frontend.

---

## 7. Frontend Architecture & Mobile Performance

- **Mobile-first CSS (`frontend/css/theme-override.css`):**
  - Single-row flex topbars across `/student`, `/volunteer`, and `/admin` (`MENU · ENVISION · ACTIONS`, uniform `36px` height, no wrapping).
  - Removed heavy intro overlays, particle canvases, and `backdrop-filter` blurs so scrolling and tapping run smoothly on phones.
  - `touch-action: manipulation` removes the 300ms mobile tap delay, and `font-size: 16px` prevents iOS Safari auto-zooming on inputs.
- **Reliable QR Scanning (`volunteer.html` + `volunteer.js`):**
  - Uses native `BarcodeDetector` when supported by the browser, with a **locally vendored** `jsQR` fallback (`/static/vendor/jsqr.min.js`) so scanning works even without external CDNs.
  - Uses a native `<label for="qr-file-input">` button for photo/camera uploads so it works reliably on iOS Safari, Android Chrome, and desktop browsers.
- **Lightweight Admin UI (`admin.html` + `admin.js`):**
  - 5 focused tabs: **Home**, **Add College**, **Add Volunteer**, **Add Games**, **Reset**.
  - Fetches uncached `/api/v1/admin/colleges` for live dropdown accuracy and uses `serverless_polling` guards + visibility-aware live sync (`pagehide` cleanup) to avoid unnecessary background requests.
  - Heavy per-student directories and unbounded scan history tables were removed from the UI so rendering stays O(number of colleges/games/volunteers) rather than growing linearly with thousands of scans.
  - Admin Activity Log filters to real admin actions and formats JSON `details` into readable English (`Name: TSDC · Code: TSDC`).
- **Stale Cache Protection (`public/sw.js`):**
  - Emits a self-unregistering cleanup service worker that deletes old browser caches so users always receive the latest deployed frontend.

---

## 8. Build & Deployment Pipeline (Vercel + Render + Neon)

```mermaid
flowchart LR
    DEV["Local Edit<br/>(frontend/, backend/)"] --> GIT["git push origin main<br/>(QR-Code-Project)"]
    GIT --> VBUILD["Vercel Build Step<br/>(npm run build:public)"]
    VBUILD --> SYNC["scripts/sync-public.mjs<br/>(Copies frontend/ -> public/, adds SHA-256 ?v= hashes)"]
    SYNC --> EDGE["Vercel Edge CDN (sin1)<br/>(Static UI + /api/:path* rewrite)"]
    GIT --> RBUILD["Render Container Build<br/>(Dockerfile — uvicorn)"]
    RBUILD --> RAPI["Render Web Service<br/>(qr-code-project-wxr3.onrender.com)"]
    EDGE -->|"Proxy /api/:path*"| RAPI
    RAPI --> NEON[("Neon PostgreSQL<br/>(ap-southeast-1 pooled SSL)")]
    GIT -.->|"Fallback config in vercel.json"| PYB["Vercel Python Function<br/>(backend/app/main.py)"]
```

### Production Configuration (`vercel.json` & `config.py`)
- **Build Command:** `npm run build:public` (`vercel.json:4`, pure zero-dependency Node.js script `scripts/sync-public.mjs` that syncs `frontend/` → `public/` with content-hashed asset URLs).
- **API Rewrite:** `vercel.json:6-11` actively rewrites `/api/:path*` to `https://qr-code-project-wxr3.onrender.com/api/:path*`, while retaining `functions["backend/app/main.py"]` (`maxDuration: 30`, `includeFiles: "{database/schema.sql,frontend/**}"`) as a serverless fallback config.
- **Container & Compose:** `Dockerfile` uses `python:3.11-slim` running `uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --proxy-headers`. `docker-compose.yml` runs `postgres:16-alpine` (mounting `./database/schema.sql`), `redis:7-alpine`, and `app` (referencing `.env.example`).
- **Database Schema Note:** `database/schema.sql` defines **16 tables** (`schema_migrations`, `colleges`, `users`, `cc_codes`, `games`, `volunteer_game_assignments`, `participations`, `score_adjustments`, `qr_scan_events`, `otp_challenges`, `sessions`, `pow_used_challenges`, `idempotency_keys`, `audit_logs`, `system_state`, `reset_snapshots`), with immutability triggers (`prevent_immutable_table_mutation()`) on both `audit_logs` (`details_json`) and `score_adjustments`, plus partial unique index `uq_participations_active_student_game` (`WHERE is_valid = TRUE`).
- **Region:** `sin1` (Singapore), co-located close to Neon `ap-southeast-1` to minimize database round-trip latency.
- **Fail-Fast Secret Validation:** In `ENVIRONMENT=prod` or on Vercel, `config.py` refuses to start unless both `JWT_SECRET` and `QR_HMAC_SECRET` are strong secrets (≥ 32 characters).
- **Content Security Policy (CSP):** Restricts scripts to `'self'`, Cloudflare Turnstile, and `https://cdn.jsdelivr.net` (for `qrcode-generator`), preventing unauthorized script injection.

### Required Backend Environment Variables (Render / Vercel Fallback)
| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | Pooled Neon PostgreSQL connection string (`?sslmode=require`) |
| `JWT_SECRET` | 32+ char random secret used to sign/verify JWT access tokens |
| `QR_HMAC_SECRET` | Separate 32+ char random secret for QR signing/config |
| `ENVIRONMENT` | `prod` (enables strict production checks & skips demo seeding) |
| `REQUIRE_OTP_ON_REGISTER` | Optional (`false` by default; set `true` to require OTP on signup) |
| `REDIS_URL` | Optional (Upstash Redis for shared cache & multi-instance rate limiting) |

---

## 9. Scalability Notes (Future Growth)

If the event scales from hundreds to **thousands of concurrent users**, the architecture already has clean upgrade paths without rewriting the app:

1. **Attach Upstash Redis (`REDIS_URL`):** Enables shared L2 caching and distributed rate limiting across multiple backend instances.
2. **Keep the Render Service Always-On (`Dockerfile`):** Production `/api/:path*` traffic is already rewritten to Render (`qr-code-project-wxr3.onrender.com`); upgrading off a sleeping/free tier eliminates spin-up latency and keeps persistent SSE live-graph streams (`/api/v1/live/graph-stream`) responsive.
3. **Keep Frontend Paginated / Aggregated:** College leaderboard queries remain fast with existing indexes on `users(college_id)`, `participations(student_id)`, `participations(game_id)`, and `participations(is_valid)`.
