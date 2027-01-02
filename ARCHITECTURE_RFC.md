# ARCHITECTURE RFC — Envision QR Event Management Platform (Rebuild)

**Status:** BRICK 0 (Forensic Audit & Target Architecture)  
**Target Scale:** `< 2,000` attendees, multi-college, multi-game, multi-volunteer stations  
**Budget Constraint:** `$0.00` infrastructure & services (no paid SMS, Redis, DB, or observability tiers)

---

## 1. Executive Summary & Target Stack

We retain **Python 3.11+ / FastAPI / Pydantic v2 / Uvicorn** as the primary runtime (aligned with `pyproject.toml`, `requirements.txt`, and `Dockerfile`), while replacing the fragile backend layers brick-by-brick with a strict layered architecture:

`Routes (Thin HTTP/SSE) -> Validation (Pydantic v2 + Edge Shield) -> Services (Domain Logic + ACID Transactions) -> Repositories (DB)`

### Stack Choices ($0.00 — Locked Decisions for <2,000 Participants)
- **Deployment Topology:** Single persistent lightweight ASGI process (Render/Railway/Fly/VM free tier behind Cloudflare Turnstile/DNS) rather than ephemeral serverless functions, ensuring long-lived SSE `Live Graph` streams, zero cold-start spikes, and bounded in-memory anti-flood protection with `$0` Redis cost.
- **Primary ACID Database ($0):** **Neon.tech PostgreSQL** (via Neon `-pooler` URL, `sslmode=require`, tight `psycopg_pool` bounds `min_size=1, max_size=5`, `timeout=5s`, `statement_timeout=5000ms`) with **SQLite WAL** (`PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`) as zero-config local/CI parity. Every non-DB flood, bad PoW, and rate-limit check drops in memory before acquiring a Neon connection.
- **Anti-Flood & Rate Limiting (Hybrid SlowAPI + Edge Shield):** Keep **SlowAPI** decorators for route-level quotas, fronted by a **pure-ASGI outer shield** (`EdgeShieldMiddleware`, before Starlette `BaseHTTPMiddleware`) enforcing `<= 16 KB` body caps, LRU-bounded token buckets (max 20k keys so IP spoofing cannot OOM), temporary IP ban-list, campus-NAT-safe composite keys (IP + email/account + QR), and Cloudflare Turnstile + stateless SHA-256 PoW fallback.
- **Auth & JWT:** `argon2-cffi` (Argon2id + login rehash), **short-lived 15-min HS256 JWT access tokens** (`alg=HS256` strictly verified, carrying `sid` + `jti`) + **DB-backed revocable `sessions` table & `HttpOnly; SameSite=Lax` refresh cookie** + bounded LRU session-revocation cache so `SIGN OUT` and deactivation take effect immediately.
- **OTP & Admin 2FA ($0):** Pluggable `VerificationProvider` supporting **Telegram Bot OTP**, **Multi-SMTP round-robin pool** with daily quota guard, **Console/Dev mock transport**, and **RFC 6238 TOTP** for Admin & Reset gates.
- **QR Tokens:** **HMAC-SHA256 rotating QR tokens** (`env2.<student_id>.<bucket>.<nonce>.<sig>`) + optional Admin-controlled manual fallback.

---

## 2. Forensic Audit of Existing Repository

### Critical Security & Auth Flaws
1. **No Token Revocation / `SIGN OUT` Is Client-Only:** `security.py:75-111` mints 480-minute (8h) stateless HS256 JWTs with no `jti`, no `sessions` table, and no logout endpoint. `frontend/js/api.js:26-30` only clears `sessionStorage`.
2. **Weak Default JWT Secret & Unchecked Header:** `config.py:13,25` defaults `jwt_secret` to `"envision-dev-secret-change-in-production"`; `decode_access_token` (`security.py:97-111`) does not check JWT header `alg == "HS256"` / `typ`.
3. **30s Auth Cache Bypasses User Deactivation & Leaks Memory:** `_USER_CACHE` (`security.py:20-22, 149-182`) is an unbounded `dict` that keeps `is_active = False` users authenticated for up to 30 seconds.
4. **Static, Low-Entropy, Never-Expiring QR Tokens:** `ENV-{CODE}-{6 HEX}` (`auth.py:106`, `admin.py:156`) has only 24 bits of entropy (seeded users use predictable `ENV-AIT-1001`), zero HMAC signature, zero expiry/rotation, and leaks student name/college via `/api/v1/qr/verify` probing (`services.py:124-146`).
5. **Dead Email Guard & Missing OTP / Turnstile / TOTP:** `PERSONAL_EMAIL_DOMAINS` (`security.py:24-36`) is defined and never called. No Turnstile/PoW gate, no OTP challenges, and no Admin/Reset TOTP exist.

### Critical Data Integrity, Concurrency & Overwrite Flaws
1. **Unconditional `UNIQUE (student_id, game_id)` Blocks Re-Participation:** `database/schema.sql:55` and `backend/app/db.py:66` prevent a student from ever being re-scored for a game once an erroneous record is invalidated (`is_valid = False`).
2. **Destructive In-Place Score Overwrites & Lost Update Race:** `correct_participation` (`services.py:462-521`) mutates `participations` directly without `FOR UPDATE` locking or a `score_adjustments` ledger, then fetches the *entire* `participations` table just to return one updated row (`services.py:515-516`).
3. **Broken Global `idempotency_key` Replay:** `submit_participation` (`services.py:178-200`) matches `idempotency_key` globally without checking `(actor_id, endpoint, payload_hash)`, returning another student's record mixed with the caller's `game_name` (`services.py:193`).
4. **Broken DB Context Manager Retry & Per-Request SQLite Connect:** `db.py:221-240` yields twice inside a `@contextmanager` on Postgres error (raising `RuntimeError`) and mixes `autocommit=True/False`; SQLite opens/closes a new connection with `PRAGMA` calls on every request behind a single `threading.RLock`.
5. **Racy Import-Time Schema Init & Demo Seeding:** `main.py:119` runs `init_schema()` + `seed_demo_data()` at module import time with a TOCTOU `SELECT COUNT(*)` -> `INSERT` race (`seed.py:9-14`) and hardcoded `"Envision@2026"` passwords.
6. **Incomplete Audit Trail & Mutable Audit Table:** `_write_audit_log` (`services.py:36-49`) is only called on participation insert/update — `login`, `register`, `admin_create_user`, and QR scans are unlogged, and `audit_logs` lacks DB triggers blocking `UPDATE`/`DELETE`.

### Anti-Flood & Scaling Flaws (1,000 req/s Threat)
1. **OOM-Vulnerable In-Memory Rate Limiter:** `rate_limit.py:20-35` uses unbounded `memory://` SlowAPI storage keyed solely by `get_remote_address` (IP spoofing at 1,000 req/s OOMs RAM; shared campus NATs lock out all 2,000 students).
2. **Unbounded Body Buffering & Slowloris Risk:** `backend/run_server.py:34-44` buffers unbounded HTTP bodies with no timeouts; `main.py` lacks a `<= 16 KB` pre-parse JSON cap, CORS allowlist, and structured `{ error: { code, message, requestId } }` responses.
3. **Cache Stampede & Blocking Redis Boot:** `cache.py:28-38` runs synchronous Redis `ping()` at import time, swallows exceptions silently, never reconnects, and falls back to an unbounded `_memory_store` dict.

### Frontend & PRD Gaps (`master-prompt.md` + `updated_on_qr_code.md` + Screenshot)
1. **Critical `admin.js:133-211` Duplicate Listener Bug:** User-provisioning setup is pasted inside `#individual-records-tbody`'s click handler AND duplicated at module scope (`lines 215-282`), firing duplicate `POST /api/v1/admin/users` calls after any ledger action click.
2. **Missing Routes & Controls:** No left navigation drawer from top-left brand badge; no `/home` page with live KPIs + `Live Graph`; no SSE `/api/live/graph-stream`; no `/reset` page with pre-reset backup, TOTP/re-auth, typed confirmation, and `CONFIRM`/`DENY` popup; cosmetic-only `• AUDIT MODE` badge; client-only `SIGN OUT`.
3. **Missing `updated_on_qr_code.md` PRD Workflows:**
   - Admin-controlled **CC Codes** + **"Other"** College / CC Name input on student registration (with normalized registry mapping).
   - Admin popup confirming newly created volunteer details + Admin ability to **edit volunteer accounts**; Volunteer **`Profile (Locked)`**, **2-screen scanning workflow** (Scanner -> Student Marks + Submit), and **privacy-restricted `History`** (student name + marks only).
   - Admin live audit log showing **total scans per volunteer** + complete scan activity.
   - `student.js:82` checks `item.result === "Winner"` (PascalCase) while backend/volunteer/admin use `"winner"` (lowercase).

---

## 3. Target Database ERD & Relational Schema (Brick 1)

```
colleges (id, name UNIQUE, code UNIQUE, cc_code, is_custom, approved, created_at)
cc_codes (id, code UNIQUE, college_name, is_active, created_by, created_at)
users (id, email UNIQUE, password_hash, full_name, role, college_id FK, custom_college_name,
       custom_cc_name, qr_secret, static_qr_code UNIQUE, totp_secret, is_active, created_at, updated_at)
games (id, name UNIQUE, category, description, winner_points, participant_points, is_active, created_at)
volunteer_game_assignments (volunteer_id FK, game_id FK, assigned_at, PRIMARY KEY (volunteer_id, game_id))
participations (id, student_id FK, game_id FK, volunteer_id FK, result, points, is_valid,
                voided_at, voided_by FK, notes, idempotency_key, created_at, updated_at)
  -- Partial unique index: UNIQUE (student_id, game_id) WHERE is_valid = 1
score_adjustments (id, participation_id FK, actor_id FK, action_type, prev_result, new_result,
                   prev_points, new_points, prev_valid, new_valid, reason, created_at)
qr_scan_events (id, volunteer_id FK, student_id FK NULL, game_id FK, token_status, outcome,
                reason, scanned_at)
otp_challenges (id, target, channel, purpose, otp_hash, salt, attempts, max_attempts,
                expires_at, consumed_at, created_at)
sessions (id, user_id FK, refresh_token_hash UNIQUE, ip_hash, user_agent, expires_at,
          revoked_at, created_at)
idempotency_keys (actor_key, endpoint, key, payload_hash, status_code, response_json,
                  expires_at, created_at, PRIMARY KEY (actor_key, endpoint, key))
audit_logs (id, request_id, actor_id FK NULL, actor_role, action, entity_type, entity_id,
            outcome, reason_code, ip_hash, details_json, created_at)
  -- Protected by BEFORE UPDATE / BEFORE DELETE immutability triggers
system_state (key PRIMARY KEY, value_json, updated_by FK NULL, updated_at)
  -- Stores `audit_mode` (`{ enabled, read_only_freeze, updated_at, actor_id }`) & `schema_version`
reset_snapshots (id, scope, backup_filename, backup_sha256, executed_by FK, created_at)
```

---

## 4. Reconciled Design Decisions (PRD + Master Prompt + UI)

1. **"Other" College & CC Code (`updated_on_qr_code.md` + `master-prompt.md`):**
   - Admins manage canonical `colleges` and `cc_codes` exclusively.
   - During student signup, selecting `Other` reveals `Enter Your College Name` and/or `Enter Your CC Name`. Registration creates/links a normalized `colleges` record (`is_custom=True`) so the student immediately appears in the `Live Graph` without fragmenting existing college names (case/whitespace normalized + Admin merge/rename support).
2. **Volunteer 2-Screen Flow & Privacy (`updated_on_qr_code.md`):**
   - Volunteer navbar has `Profile (Locked)` (read-only; editable only by Admin), `Scanner` (Screen 1 = camera/upload scanner only -> transitions on verified scan to Screen 2 = student name/college/game + Winner/Participant marks + `Submit`), and `History` (returns **only** `student_name`, `game_name`, `result`, `points`, `status`, `created_at` — zero email/PII).
3. **Rotating HMAC QR + Manual Fallback:**
   - Student portal auto-refreshes an HMAC-SHA256 rotating QR (`env2.<student_id>.<ts_bucket>.<nonce>.<sig>`, 90s validity window with ±1 bucket clock skew) every 30s and supports manual code fallback when configured.
4. **Reset Console (`master-prompt.md` + `updated_on_qr_code.md`):**
   - `/reset` displays full Student & Volunteer directories, pre-reset downloadable JSON/SQL backup (`GET /api/admin/reset/backup`), scope selector (`scores_only`, `users_only`, `full_reset`), re-auth password + RFC 6238 TOTP + typed phrase, and the two-button modal (**CONFIRM** left, **DENY** right).
5. **Dual API Prefix Support:**
   - Expose clean canonical `/api/...` routes per `master-prompt.md` **and** preserve `/api/v1/...` route aliases where appropriate during transition so Brick 8 integrates smoothly and tests remain unambiguous.
