# Backend Workflow Guide

This document details the internal execution flow of the **FastAPI (ASGI)** backend (`backend/app/`), from incoming HTTP request ingestion through middleware, security, domain services, and real-time event broadcasting.

---

## 1. Application Bootstrap & Lifespan (`backend/app/main.py`)

When Uvicorn starts `backend.app.main:app`:
1. **Configuration Validation (`config.py`):** Loads environment variables and `.env`. In `ENVIRONMENT=prod`, startup fails fast unless `JWT_SECRET` and `QR_HMAC_SECRET` are `>= 32` characters, `ENVISION_ADMIN_PASSWORD` is set, and `DISABLE_CHALLENGE_FOR_TESTS` is `false`.
2. **Database & Schema Init (`db.py`):** Initializes the `psycopg3` connection pool (Neon PostgreSQL) or SQLite WAL adapter, runs idempotent schema migrations (avoiding Postgres `AccessExclusiveLock` deadlocks), and closes pools cleanly on startup failure.
3. **Seeding (`seed.py`):** Seeds canonical colleges/games and root admin (skipping demo accounts in `prod`).
4. **Services & Middleware Wiring:** Initializes `CacheService` (L1 LRU + optional Redis L2), `BoundedTokenBucketShield`, `LiveGraphAggregator`, `OTPService`, `ChallengeService`, and mounts middleware outer-to-inner.

---

## 2. HTTP Request & Middleware Pipeline

Every request travels through four middleware layers before reaching a route handler:

```mermaid
flowchart TD
    IN["Incoming HTTP Request"] --> M1["1. EdgeShieldMiddleware (Pure ASGI)<br/>X-Request-Id, 16KB body cap, CSRF check,<br/>runtime app.state.shield, TRUSTED_PROXIES, security headers"]
    M1 --> M2["2. HttpPerformanceEngineMiddleware<br/>Measures DB, hashing, serialization & slow-request telemetry"]
    M2 --> M3["3. APIRateLimitMiddleware (SlowAPI)<br/>Route-level rate limits + Retry-After headers"]
    M3 --> M4["4. CORSMiddleware<br/>Explicit origin/method/header allowlist"]
    M4 --> RT["FastAPI Router<br/>Pydantic v2 StrictSchema + RBAC Dependency"]
    RT --> SVC["Service Layer<br/>Domain Rules + ACID DB Transaction"]
    SVC --> OUT["FastJSONResponse (orjson)<br/>Standardized JSON / Error Envelope"]
```

### Key Middleware Mechanics
- **Runtime Shield Resolution:** `EdgeShieldMiddleware._resolve_shield` prefers `app.state.shield` (falling back to the init-time shield) so dynamic configuration and test overrides take effect immediately.
- **Composite Rate-Limit Keys (`rate_limit.py`):**
  - Authenticated JWT users receive isolated `user:<sub_id>` buckets (preventing campus-NAT lockouts).
  - Unauthenticated auth/OTP routes use `ip:<ip>:<email_hash>` composite keys + optional `nat_ip_burst` cap + global burst ceiling (`global:__all__`).
  - Rejected floods short-circuit in RAM before acquiring any database connection.
- **Payload Caps:** Pre-parse `Content-Length` and streaming body checks enforce `16 KB` on standard JSON endpoints (`1 MB` on `/api/admin/users/import-csv`).

---

## 3. Authentication, Sessions & RBAC (`security.py`, `otp.py`, `routers/auth.py`)

```mermaid
flowchart LR
    C["GET /auth/challenge"] --> V["Verify Turnstile / SHA-256 PoW"]
    V --> P["Argon2id Verify + Transparent Rehash"]
    P --> S["Create DB Session Row + Mint 15m HS256 JWT"]
    S --> R["Set HttpOnly Refresh Cookie (12h)"]
    R --> G["Protected Route:<br/>Verify JWT + Active Session + RBAC Role"]
```

- **Password Security:** Argon2id hashing (`argon2-cffi`) with automatic rehash on login when parameters upgrade.
- **Revocable Sessions:** Every JWT carries `sub`, `role`, `sid`, and `jti`. Logout or user deactivation revokes the `sessions` row and invalidates the bounded LRU revocation cache (bypassed on serverless runtimes so cross-instance revocations apply immediately).
- **Admin 2FA:** RFC 6238 TOTP (`verify_and_consume_totp`) tracks `users.totp_last_used_step` to block replay attacks within the ±1 time-step window.
- **Pluggable OTP (`otp.py`):** Supports Telegram Bot API, Multi-SMTP round-robin pool (with per-relay daily quotas and exponential-backoff circuit breakers), and Dev mock transport.

---

## 4. Core Domain Service Workflows

### A. Rotating QR Issuance & Verification (`services/qr_service.py`)
1. **Issuance (`GET /api/v1/students/me/qr`):** Loads the student's `qr_secret`, computes the current time bucket (`int(time // QR_ROTATION_SECONDS)`), and returns a signed `env2.<student_id>.<bucket>.<nonce>.<sig>` token with `refresh_after_s`.
2. **Verification (`POST /api/v1/qr/verify`):** Validates the HMAC signature across the ±1 bucket window (`QR_WINDOW_BUCKETS=3`), checks `ALLOW_STATIC_QR_FALLBACK` only when explicitly enabled, confirms volunteer game assignment, and checks for existing active participation.

### B. Atomic Scoring & Idempotency (`services/volunteer_service.py`)
1. Checks `AUDIT_MODE` (`423 AUDIT_MODE_ACTIVE` if frozen).
2. Checks `idempotency_keys` / `participations.idempotency_key` to replay prior successful responses safely on retries.
3. Opens an ACID transaction: locks the student row, enforces the one-active-record-per-student-per-game rule, reads authoritative `winner_points`/`participant_points` from `games`, inserts into `participations`, writes an immutable `audit_logs` record, commits, and notifies `LiveGraphAggregator` + invalidates competition caches.

### C. Live Graph SSE Fanout (`services/live_graph.py`)
- Debounces score updates (`2s` window) and broadcasts aggregated college standings to up to `250` concurrent `/api/live/graph-stream` SSE subscribers from memory (with `15s` heartbeats and per-user stream caps), avoiding per-viewer database polling.

### D. Admin & Scoped Reset Pipeline (`services/admin_service.py`, `services/reset_service.py`)
- **Score Adjustments:** Enforces a strict state machine (`VERIFY`, `CORRECT_SCORE`, `REVERSE`, `RESTORE`) with mandatory audit reasons, writing immutable rows to `score_adjustments` and `audit_logs`.
- **Scoped Resets:** Requires Admin password, TOTP 2FA verification, and exact confirmation phrase (`CONFIRM RESET <SCOPE>`). Writes an atomic secret-redacted JSON backup with SHA-256 checksum before executing `scores_only`, `users_only`, or `full_reset`.

---

## 5. Error Handling & Telemetry (`engine/`)
- All unhandled and domain exceptions map to a uniform JSON envelope: `{ "error": { "code", "message", "requestId" } }`.
- `backend/app/engine/` provides `orjson` serialization (`fast_json.py`), phase timing (`timing.py`), metrics aggregation (`metrics.py`), and slow-request logging (`http_engine.py`).
