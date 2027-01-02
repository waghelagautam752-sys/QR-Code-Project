# Database Workflow & Data Integrity Guide

This document covers the persistence layer of **Envision Arena** (`database/schema.sql`, `backend/app/db.py`), including the dual PostgreSQL/SQLite adapter, schema relationships, ACID transaction patterns, and immutability guarantees.

---

## 1. Dual-Engine Database Adapter (`backend/app/db.py`)

`Database` provides a unified query and transaction interface across two backends:

| Environment | Engine | Connection & Tuning |
| --- | --- | --- |
| **Production / Staging** | **Neon PostgreSQL** (`-pooler`) | `psycopg3` (`psycopg_pool.ConnectionPool`), `min_size=1`, `max_size=5`, `timeout=5.0s`, `statement_timeout=5000ms`, `sslmode=require`, `prepare_threshold=None` (pooler-safe) |
| **Local Dev / CI Tests** | **SQLite WAL** | `PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000` |

### Adapter Responsibilities
- **Placeholder Translation:** Queries use `?` placeholders; `db.py` translates them to `%s` for PostgreSQL automatically.
- **Typed Exception Mapping:** Translates engine-specific errors into domain exceptions (`DuplicateRecordError`, `ForeignKeyViolationError`, `IntegrityConstraintError`, `DatabasePoolTimeoutError`).
- **Deadlock-Safe Startup:** `init_schema()` runs idempotent DDL and column backfills (such as `ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT`) while avoiding PostgreSQL `AccessExclusiveLock` startup deadlocks, and closes pools cleanly on failure.
- **Slow-Query Telemetry:** Logs structured `db_slow_query` warnings with SQL hash and duration when queries exceed the latency threshold.

---

## 2. Schema Architecture (16 Tables)

`database/schema.sql` defines 16 normalized tables grouped into five domains:

```mermaid
erDiagram
    colleges ||--o{ users : "enrolls"
    colleges ||--o{ cc_codes : "issues"
    users ||--o{ sessions : "authenticates"
    users ||--o{ volunteer_game_assignments : "assigned"
    games ||--o{ volunteer_game_assignments : "staffed_by"
    users ||--o{ participations : "student_id"
    users ||--o{ participations : "volunteer_id"
    games ||--o{ participations : "game_id"
    participations ||--o{ score_adjustments : "adjusted_by"
    users ||--o{ qr_scan_events : "scanned_or_scanner"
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
        text phone
        text password_hash
        varchar role
        int college_id FK
        varchar custom_college_name
        varchar static_qr_code UK
        text qr_secret
        text totp_secret
        bigint totp_last_used_step
        boolean is_active
        timestamptz created_at
    }

    games {
        int id PK
        varchar name UK
        varchar category
        int winner_points
        int participant_points
        boolean is_active
    }

    participations {
        int id PK
        int student_id FK
        int game_id FK
        int volunteer_id FK
        varchar result
        int points
        boolean is_valid
        varchar idempotency_key UK
        timestamptz created_at
    }
```

### Complete Table Inventory
- **Core Competition:** `colleges`, `cc_codes`, `users`, `games`, `volunteer_game_assignments`, `participations`
- **Audit & Integrity:** `score_adjustments`, `qr_scan_events`, `audit_logs`
- **Auth & Anti-Abuse:** `sessions`, `otp_challenges`, `pow_used_challenges`, `idempotency_keys`
- **Operations & Migrations:** `schema_migrations`, `system_state`, `reset_snapshots`

---

## 3. Core Database Workflows

### A. Authoritative Scoring & Leaderboard Aggregation
- College totals are **never** stored as mutable counters; they are always aggregated relationally:
  ```sql
  SELECT c.id, c.name, COALESCE(SUM(p.points), 0) AS total_points
  FROM colleges c
  LEFT JOIN users u ON u.college_id = c.id AND u.role = 'student'
  LEFT JOIN participations p ON p.student_id = u.id AND p.is_valid = TRUE
  GROUP BY c.id, c.name
  ORDER BY total_points DESC;
  ```
- **Duplicate Prevention:** Partial unique index `uq_participations_active_student_game ON participations (student_id, game_id) WHERE is_valid = TRUE` guarantees a student can only hold one active score per game, while allowing re-entry only after an audited `REVERSE` marks the prior row `is_valid = FALSE`.

### B. ACID Write Transaction Pattern

```mermaid
flowchart LR
    B["BEGIN TRANSACTION"] --> L["Lock Target Row / Check Idempotency Key"]
    L --> C["Validate Constraints & Business Rules"]
    C --> W["INSERT / UPDATE Core Table"]
    W --> A["INSERT Immutable Audit Record"]
    A --> CM["COMMIT"]
    C -.->|"Constraint / Rule Failure"| RB["ROLLBACK + Typed Error"]
```

### C. Immutability Triggers
- `prevent_immutable_table_mutation()` (`BEFORE UPDATE OR DELETE`) is attached to both **`audit_logs`** and **`score_adjustments`** in PostgreSQL (and mirrored in SQLite triggers). Any attempt to alter or delete historical audit or adjustment entries raises an exception at the database layer.

### D. Backup & Scoped Reset Workflow
Before any reset executes (`POST /api/admin/reset/execute`):
1. The service exports a **secret-redacted JSON snapshot** (omitting `password_hash`, `totp_secret`, `qr_secret`, `refresh_token_hash`), writes it atomically to `ENVISION_BACKUP_DIR`, and records its SHA-256 hash in `reset_snapshots`.
2. Inside a single transaction, rows are deleted according to scope:
   - **`scores_only`:** Clears `participations`, `qr_scan_events` (preserves users, colleges, games, `idempotency_keys`, `audit_logs`, `reset_snapshots`).
   - **`users_only`:** Clears scores + non-admin `users`, `volunteer_game_assignments`, `otp_challenges`, non-admin `sessions`.
   - **`full_reset`:** Clears users + custom colleges, `cc_codes`, games, `system_state` (`audit_mode`), then re-seeds canonical defaults while preserving root admin, `audit_logs`, and `reset_snapshots`.
3. Writes a surviving `SYSTEM_RESET` row into `audit_logs`.
