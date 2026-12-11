# ENVISION — Project Summary & Status

**Envision** is a QR-based inter-college event management and college competition platform.

---

## 1. Core Competition & Scoring Rules

- **College vs. College:** Students participate individually in games, and their earned points contribute to their college's cumulative score.
- **Scoring:**
  - **Winner of a game:** `10` points
  - **Other eligible participants:** `5` points
- **Formula:** `College Total Score = Sum of all valid points earned by students belonging to that college`
- **Tie Handling:** If two or more colleges tie at the highest score, Envision explicitly reports a tie (`is_tie: true`, `tied_colleges`) and surfaces the documented tie-breaking rule instead of silently choosing a winner.
- **Privacy:** There is **no public individual student leaderboard**. Students only see their own profile, unique QR pass, and per-game results.

---

## 2. Implemented Features & Key Functions

### Backend ([`backend/app/`](backend/app/main.py))
- **Database ([`db.py`](backend/app/db.py), [`schema.sql`](database/schema.sql)):**
  - Normalized PostgreSQL schema (`colleges`, `users`, `games`, `volunteer_game_assignments`, `participations`, `audit_logs`) with `UNIQUE (student_id, game_id)`, `UNIQUE (idempotency_key)`, foreign keys, and indexes.
  - Thread-safe SQLite adapter for local/isolated testing.
- **Security & RBAC ([`security.py`](backend/app/security.py)):**
  - `hash_password` / `verify_password` (Argon2)
  - `create_access_token` / `decode_access_token` (HS256 JWT)
  - `validate_college_email` (validates email format; accepts both institutional and personal emails)
  - `require_student`, `require_volunteer`, `require_admin`
- **Business Logic & Scoring ([`services.py`](backend/app/services.py)):**
  - `verify_volunteer_game_assignment` & `verify_qr_for_game` — checks volunteer assignment, student QR validity, and duplicate participation.
  - `submit_participation` — transactional score recording (`10` or `5` points computed authoritatively), idempotency replay protection, audit logging, and cache invalidation.
  - `compute_college_leaderboard` & `determine_winner` — authoritative college score aggregation, standard competition ranking, and explicit tie detection.
  - `get_admin_dashboard`, `get_admin_individual_records`, `correct_participation`, `get_audit_logs` — admin oversight, score corrections/reversals, and audit trail.
- **Caching & Rate Limiting ([`cache.py`](backend/app/cache.py), [`rate_limit.py`](backend/app/rate_limit.py)):**
  - `CacheService` backed by Redis (with in-memory fallback) for `envision:admin:college_leaderboard` and `envision:admin:event_stats`, plus `invalidate_competition_caches()`.
  - SlowAPI per-IP limits: 120/min for `/api/` by default, 5/min for login and registration, 30/min for QR verification, 60/min for participation submission, 10/min for admin user creation. Memory storage by default; `RATE_LIMIT_STORAGE_URI` switches to Redis.
- **Transport & headers:** Uvicorn proxy-header support (`FORWARDED_ALLOW_IPS`), security headers, and a health endpoint reporting database and Redis status.
- **API Routers:**
  - [`auth.py`](backend/app/routers/auth.py): `POST /api/v1/auth/login`, `GET /api/v1/auth/me`, `GET /api/v1/auth/colleges`, `POST /api/v1/auth/register`
  - [`students.py`](backend/app/routers/students.py): `GET /api/v1/students/me`, `GET /api/v1/students/me/qr`, `GET /api/v1/students/me/participation`
  - [`volunteers.py`](backend/app/routers/volunteers.py): `GET /api/v1/volunteers/me/games`, `POST /api/v1/qr/verify`, `POST /api/v1/participation`
  - [`admin.py`](backend/app/routers/admin.py): `GET /api/v1/admin/dashboard`, `/colleges/scores`, `/leaderboard/colleges`, `/leaderboard/students`, `/winner`, `/games`, `/audit-logs`, `POST /api/v1/admin/users`, `PATCH /api/v1/admin/participation/{id}`

### Frontend ([`frontend/`](frontend/index.html))
- **Auth:** [`index.html`](frontend/index.html) (Sign In) & [`signup.html`](frontend/signup.html) (Student Self-Registration with automatic QR pass generation).
- **Student Portal ([`student.html`](frontend/student.html), [`qr.js`](frontend/js/qr.js)):** Crisp ISO/IEC 18004 SVG QR pass + personal per-game participation history.
- **Volunteer Portal ([`volunteer.html`](frontend/volunteer.html), [`volunteer.js`](frontend/js/volunteer.js)):** Persistent camera QR scanner (native `BarcodeDetector` + downscaled `jsQR` fallback), in-flight lock & scan cooldown deduplication, immediate detection feedback, loading state, and result submission.
- **Admin Portal ([`admin.html`](frontend/admin.html), [`admin.js`](frontend/js/admin.js)):** Competition stats, college leaderboard, winner/tie banner, individual audit records with reverse/correct actions, multi-user/volunteer creation, and audit logs.
- **Design System ([`styles.css`](frontend/css/styles.css)):** Clean, responsive light-slate institutional UI for desktop, tablet, and mobile.

---

## 3. Verification

- **Automated Backend Tests ([`test_envision.py`](backend/tests/test_envision.py)):**
  - `python3 -m pytest -v` → **14 passed** (RBAC isolation, unassigned game rejection, college score aggregation, duplicate & concurrent submission protection, tie handling, score correction/reversal, QR verification workflow, personal-email registration, branding check, SlowAPI 429 enforcement, health reporting, and security headers).
- **Frontend JS Syntax Check:**
  - `node --check` passed on all 6 JS modules (`login.js`, `signup.js`, `student.js`, `volunteer.js`, `admin.js`, `qr.js`).

---

## 4. Remaining / Optional Tasks for Live Event Production

Full phased plan with acceptance criteria: [`docs/MVP_PLAN.md`](docs/MVP_PLAN.md).

1. **HTTPS for Mobile Camera Scanning:** Browsers require HTTPS (except `localhost`) to access the phone camera on campus Wi-Fi/LAN. Put Nginx/Caddy or a reverse proxy with TLS in front of Uvicorn for multi-device volunteer phones.
2. **PostgreSQL Connection Pooling:** `db.py` currently opens a new `psycopg.connect()` per request; adding `psycopg_pool.ConnectionPool` (or PgBouncer) will improve throughput under 2,000+ concurrent users.
3. **Campus Wi-Fi Rate Limit Tuning:** Raise `RATE_LIMIT_REQUESTS` (default `120`/min per IP in [`config.py`](backend/app/config.py)) or switch rate limiting to per-user ID so users behind a shared campus NAT IP don't hit `429`.
4. **Admin CRUD for Colleges & Games:** Currently colleges and games are seeded via [`seed.py`](backend/app/seed.py) or SQL; optionally add Admin UI forms (`POST /api/v1/admin/colleges`, `POST /api/v1/admin/games`) to manage them from the browser.
5. **Production PostgreSQL + Redis Integration Test Run:** Run the pytest suite directly against live PostgreSQL + Redis (currently pytest runs against the SQLite + in-memory fallback).
