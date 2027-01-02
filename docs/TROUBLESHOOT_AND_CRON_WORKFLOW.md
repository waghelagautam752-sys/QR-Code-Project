# Troubleshooting & Cron Job Workflow Guide

This document provides an operational troubleshooting runbook for **Envision Arena** (Vercel + Render + Neon PostgreSQL) and defines the planned **Cron Job workflow architecture** (code snippets to be added later).

---

## Part 1: Troubleshooting Workflow

### Quick Diagnostic Triage Flow

```mermaid
flowchart TD
    S["Incident Reported"] --> H["1. Check GET /api/health"]
    H -->|"5xx / Timeout"| R["Inspect Render Logs & Container State<br/>(Cold start, OOM, startup secret check)"]
    H -->|"database: error"| D["Inspect Neon PostgreSQL<br/>(-pooler URL, SSL, pool exhaustion, statement_timeout)"]
    H -->|"200 OK"| F["Check Browser Network Tab & X-Request-Id"]
    F -->|"429 RATE_LIMITED"| RL["Check EdgeShield / TRUSTED_PROXIES / NAT Limits"]
    F -->|"401 / 403 / 423"| AU["Check JWT Expiry, Session Revocation, RBAC, or AUDIT_MODE"]
    F -->|"409 / QR Invalid"| QR["Check QR Clock Skew, Rotation Window, or Duplicate Scan"]
```

---

### Common Failure Modes & Fixes

| Symptom | Likely Root Cause | Diagnostic Check | Resolution |
| --- | --- | --- | --- |
| **Backend fails to boot in `prod`** | Missing/short `JWT_SECRET` or `QR_HMAC_SECRET` (`< 32` chars), missing `ENVISION_ADMIN_PASSWORD`, or `DISABLE_CHALLENGE_FOR_TESTS=true` | Check Render deploy logs for `ValueError` from `config.py` | Set strong 48-byte secrets in Render env vars and ensure `DISABLE_CHALLENGE_FOR_TESTS=false`. |
| **First API request stalls 15–50s** | Render service spun down due to inactivity | Check Render metrics / `X-Request-Id` timing | Upgrade to an always-on Render tier or configure the **Keep-Alive Warm Ping** cron job below. |
| **`503` / `DatabasePoolTimeoutError`** | Neon `-pooler` saturation (`max_size=5`) or slow unindexed query exceeding `DB_STATEMENT_TIMEOUT_MS` (`5000ms`) | Search logs for `db_slow_query` and `PoolTimeout` | Verify `DATABASE_URL` uses Neon's `-pooler` host with `sslmode=require`; tune `DB_POOL_MAX_SIZE` cautiously within Neon limits. |
| **Postgres startup lock / deadlock** | Concurrent container boot running DDL | Check startup logs for `AccessExclusiveLock` | Ensure `db.py` deadlock-safe startup migration path is deployed and avoid parallel cold deploys. |
| **Mass `429 RATE_LIMITED` on campus Wi-Fi** | Shared college NAT IP hitting strict auth/NAT thresholds or wrong `TRUSTED_PROXIES` config | Check `edge_shield_rate_limited` log (`rule`, `ip_hash`) | Verify `TRUSTED_PROXIES` includes Cloudflare/Render proxy CIDRs and adjust `SHIELD_AUTH_REQUESTS` / `SHIELD_NAT_IP_REQUESTS` env vars. |
| **`401 INVALID_QR` on valid student phone** | Student screen frozen on expired `env2.` token (> 90s old) or device clock skew | Inspect `/api/v1/qr/verify` response code & server UTC time | Have student reload `/student` so `student.js` fetches a fresh `env2.` token; only enable `ALLOW_STATIC_QR_FALLBACK=true` for printed-badge emergencies. |
| **`423 AUDIT_MODE_ACTIVE` on scans/signups** | Admin enabled read-only freeze | Check `GET /api/health` → `audit_mode.read_only_freeze` | Expected post-event state; Admin can disable via `/admin` Audit Mode toggle if event is still live. |
| **Stale frontend UI after deploy** | Old browser Service Worker cache | Check DevTools → Application → Service Workers | Verify `/sw.js` serves the self-unregistering cleanup worker (`Cache-Control: no-cache`) and hard-reload. |
| **SSE Live Graph drops or lags** | Reverse proxy buffering or Render restart | Inspect `/api/live/graph-stream` response headers | Confirm `X-Accel-Buffering: no` and `Cache-Control: no-cache, no-transform`; client automatically falls back to `/api/live/graph-snapshot` polling. |

---

## Part 2: Cron Job Workflow Architecture

> **Status:** Architecture & schedule blueprint ready — **implementation code will be added later.**

Scheduled background jobs keep the production stack warm, prune expired ephemeral records, verify database health, and capture off-box backups without adding manual event-day overhead.

```mermaid
flowchart LR
    CRON["Cron Scheduler<br/>(GitHub Actions / Render Cron / External Trigger)"] --> J1["1. Keep-Alive Health Ping<br/>(Every 5–10 min during event)"]
    CRON --> J2["2. Ephemeral Table Pruning<br/>(Every 15–60 min)"]
    CRON --> J3["3. Off-Box Backup Snapshot<br/>(Hourly / Pre-Event / Post-Event)"]
    CRON --> J4["4. Integrity & Anomaly Audit<br/>(Daily / Pre-Close)"]

    J1 --> API["GET /api/health"]
    J2 --> DB[("Neon PostgreSQL<br/>sessions, otp_challenges,<br/>pow_used_challenges, idempotency_keys")]
    J3 --> BKP["GET /api/admin/reset/backup<br/>+ SHA-256 Verification -> Object Storage"]
    J4 --> ALERT["Alert Channel<br/>(Telegram / Webhook / Email)"]
```

---

### Planned Cron Jobs

#### 1. Backend Keep-Alive & Health Monitor
- **Cadence:** Every `5–10` minutes (active during event window).
- **Target:** `GET https://<domain>/api/health`
- **Purpose:** Keeps the Render ASGI container warm, verifies `status == "ok"` and `database == "ok"`, and alerts if latency spikes or health degrades.
- **Code Placeholder:**
  ```text
  # TODO: Add cron trigger script / GitHub Actions workflow or Render Cron job code here.
  ```

#### 2. Expired Ephemeral Record Cleanup
- **Cadence:** Every `30–60` minutes.
- **Target Tables:** `sessions` (expired/revoked), `otp_challenges` (expired/consumed), `pow_used_challenges` (expired), `idempotency_keys` (expired).
- **Purpose:** Prevents table bloat on Neon PostgreSQL and keeps auth/idempotency index lookups fast throughout multi-day fests.
- **Code Placeholder:**
  ```text
  # TODO: Add SQL cleanup job / Python CLI command code here.
  ```

#### 3. Automated Off-Box Backup & Checksum Verification
- **Cadence:** Hourly during live event + once post-event before `AUDIT_MODE` unlock/reset.
- **Target:** `GET /api/admin/reset/backup` (authenticated service-admin token) → compare payload SHA-256 against `X-Backup-SHA256` → archive to durable storage (S3/R2/GitHub Artifact/encrypted bucket).
- **Purpose:** Protects against ephemeral container disk loss on Render redeploys.
- **Code Placeholder:**
  ```text
  # TODO: Add backup fetch, SHA-256 verification, and upload script code here.
  ```

#### 4. Competition Integrity & Anomaly Check
- **Cadence:** Every `60` minutes during event / daily off-event.
- **Checks:**
  - Verify zero duplicate active `(student_id, game_id)` rows in `participations`.
  - Flag pending unapproved `"Other"` custom colleges awaiting Admin merge/approval.
  - Report spike in `429` rate-limit events or `qr_scan_events` failures to ops channel.
- **Code Placeholder:**
  ```text
  # TODO: Add integrity check query & notification webhook code here.
  ```
