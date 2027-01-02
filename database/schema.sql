-- ENVISION — Inter-College Competition Platform
-- Normalized PostgreSQL / Neon.tech Database Schema (Brick 1)

-- ---------------------------------------------------------------------------
-- 1. Schema Migration Tracking
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR(64) PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    checksum VARCHAR(64) NOT NULL DEFAULT '',
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 2. Colleges, Users & Admin-Controlled CC Codes
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS colleges (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL UNIQUE,
    code VARCHAR(64) NOT NULL UNIQUE,
    cc_code VARCHAR(64),
    is_custom BOOLEAN NOT NULL DEFAULT FALSE,
    approved BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name VARCHAR(255) NOT NULL,
    phone TEXT,
    role VARCHAR(32) NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
    college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
    custom_college_name VARCHAR(255),
    custom_cc_name VARCHAR(255),
    qr_secret VARCHAR(128),
    static_qr_code VARCHAR(128),
    totp_secret VARCHAR(128),
    totp_last_used_step INTEGER,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_student_college CHECK (
        (
            role = 'student'
            AND (
                college_id IS NOT NULL
                OR (custom_college_name IS NOT NULL AND BTRIM(custom_college_name) <> '')
            )
        )
        OR (role IN ('volunteer', 'admin'))
    )
);

CREATE TABLE IF NOT EXISTS cc_codes (
    id SERIAL PRIMARY KEY,
    code VARCHAR(64) NOT NULL UNIQUE,
    college_name VARCHAR(255) NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 3. Games & Volunteer Assignments
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS games (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL UNIQUE,
    category VARCHAR(100) NOT NULL DEFAULT 'General',
    description TEXT NOT NULL DEFAULT '',
    winner_points INTEGER NOT NULL DEFAULT 10 CHECK (winner_points >= 0),
    participant_points INTEGER NOT NULL DEFAULT 5 CHECK (participant_points >= 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS volunteer_game_assignments (
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (volunteer_id, game_id)
);

-- ---------------------------------------------------------------------------
-- 4. Participations & Immutable Score Adjustments Ledger
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS participations (
    id SERIAL PRIMARY KEY,
    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    result VARCHAR(32) NOT NULL CHECK (result IN ('winner', 'participant')),
    points INTEGER NOT NULL CHECK (points >= 0),
    is_valid BOOLEAN NOT NULL DEFAULT TRUE,
    voided_at TIMESTAMPTZ,
    voided_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    notes TEXT NOT NULL DEFAULT '',
    idempotency_key VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Allow re-participation once an erroneous record is voided (is_valid = FALSE),
-- while guaranteeing at most one active record per (student_id, game_id).
-- uq_participations_active_student_game moved to Section 7 after legacy upgrades
-- (student_id, game_id)
-- WHERE is_valid = TRUE;

CREATE TABLE IF NOT EXISTS score_adjustments (
    id SERIAL PRIMARY KEY,
    participation_id INTEGER NOT NULL REFERENCES participations(id) ON DELETE RESTRICT,
    actor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    action_type VARCHAR(32) NOT NULL CHECK (
        action_type IN ('VERIFY', 'CORRECT_SCORE', 'REVERSE', 'RESTORE')
    ),
    prev_result VARCHAR(32),
    new_result VARCHAR(32),
    prev_points INTEGER,
    new_points INTEGER,
    prev_valid BOOLEAN,
    new_valid BOOLEAN,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 5. QR Scan Events, OTP Challenges, Sessions & Idempotency
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS qr_scan_events (
    id SERIAL PRIMARY KEY,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    student_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    token_status VARCHAR(32) NOT NULL,
    outcome VARCHAR(32) NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS otp_challenges (
    id SERIAL PRIMARY KEY,
    target VARCHAR(255) NOT NULL,
    channel VARCHAR(32) NOT NULL CHECK (channel IN ('telegram', 'email', 'dev')),
    purpose VARCHAR(32) NOT NULL CHECK (purpose IN ('register', 'login', 'reset')),
    otp_hash VARCHAR(128) NOT NULL,
    salt VARCHAR(64) NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    refresh_token_hash VARCHAR(128) NOT NULL UNIQUE,
    ip_hash VARCHAR(128) NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    rotated_to_session_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pow_used_challenges (
    challenge_id VARCHAR(64) PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    actor_key VARCHAR(128) NOT NULL,
    endpoint VARCHAR(255) NOT NULL,
    key VARCHAR(128) NOT NULL,
    payload_hash VARCHAR(128) NOT NULL,
    status_code INTEGER NOT NULL,
    response_json JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (actor_key, endpoint, key)
);

-- ---------------------------------------------------------------------------
-- 6. Immutable Audit Logs, System State & Reset Snapshots
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_logs (
    id SERIAL PRIMARY KEY,
    request_id VARCHAR(64) NOT NULL DEFAULT '',
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_role VARCHAR(32) NOT NULL DEFAULT 'anonymous',
    action VARCHAR(64) NOT NULL,
    entity_type VARCHAR(64) NOT NULL,
    entity_id TEXT,
    outcome VARCHAR(32) NOT NULL DEFAULT 'success',
    reason_code VARCHAR(64) NOT NULL DEFAULT '',
    ip_hash VARCHAR(128) NOT NULL DEFAULT '',
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS system_state (
    key VARCHAR(64) PRIMARY KEY,
    value_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reset_snapshots (
    id SERIAL PRIMARY KEY,
    scope VARCHAR(32) NOT NULL CHECK (scope IN ('scores_only', 'users_only', 'full_reset')),
    backup_filename VARCHAR(255) NOT NULL,
    backup_sha256 VARCHAR(64) NOT NULL,
    executed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 6.5. Idempotent Legacy Column Upgrades & Backfills
-- ---------------------------------------------------------------------------
ALTER TABLE colleges ADD COLUMN IF NOT EXISTS cc_code VARCHAR(64);
ALTER TABLE colleges ADD COLUMN IF NOT EXISTS is_custom BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE colleges ADD COLUMN IF NOT EXISTS approved BOOLEAN NOT NULL DEFAULT TRUE;

ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS custom_college_name VARCHAR(255);
ALTER TABLE users ADD COLUMN IF NOT EXISTS custom_cc_name VARCHAR(255);
ALTER TABLE users ADD COLUMN IF NOT EXISTS qr_secret VARCHAR(128);
ALTER TABLE users ADD COLUMN IF NOT EXISTS static_qr_code VARCHAR(128);
ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret VARCHAR(128);
ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_last_used_step INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

ALTER TABLE games ADD COLUMN IF NOT EXISTS winner_points INTEGER NOT NULL DEFAULT 10 CHECK (winner_points >= 0);
ALTER TABLE games ADD COLUMN IF NOT EXISTS participant_points INTEGER NOT NULL DEFAULT 5 CHECK (participant_points >= 0);

ALTER TABLE participations ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ;
ALTER TABLE participations ADD COLUMN IF NOT EXISTS voided_by INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE participations DROP CONSTRAINT IF EXISTS uq_student_game;
ALTER TABLE participations DROP CONSTRAINT IF EXISTS chk_result_points;

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS rotated_to_session_id VARCHAR(64);

ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS request_id VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS actor_role VARCHAR(32) NOT NULL DEFAULT 'anonymous';
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS outcome VARCHAR(32) NOT NULL DEFAULT 'success';
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS reason_code VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS ip_hash VARCHAR(128) NOT NULL DEFAULT '';
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS details_json JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_student_college'
          AND conrelid = 'users'::regclass
          AND pg_get_constraintdef(oid) ILIKE '%qr_token%'
    ) THEN
        ALTER TABLE users DROP CONSTRAINT chk_student_college;
        ALTER TABLE users ADD CONSTRAINT chk_student_college CHECK (
            (
                role = 'student'
                AND (
                    college_id IS NOT NULL
                    OR (custom_college_name IS NOT NULL AND BTRIM(custom_college_name) <> '')
                )
            )
            OR (role IN ('volunteer', 'admin'))
        );
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'users' AND column_name = 'qr_token'
    ) THEN
        UPDATE users
        SET static_qr_code = BTRIM(qr_token)
        WHERE qr_token IS NOT NULL
          AND BTRIM(qr_token) <> ''
          AND (static_qr_code IS NULL OR BTRIM(static_qr_code) = '')
          AND BTRIM(qr_token) NOT IN (
              SELECT static_qr_code FROM users WHERE static_qr_code IS NOT NULL
          );
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'audit_logs'
          AND column_name = 'details' AND data_type = 'jsonb'
    ) THEN
        IF EXISTS (
            SELECT 1 FROM audit_logs
            WHERE details IS NOT NULL
              AND details <> '{}'::jsonb
              AND (details_json IS NULL OR details_json = '{}'::jsonb)
        ) THEN
            DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs;
            UPDATE audit_logs
            SET details_json = details
            WHERE details IS NOT NULL
              AND details <> '{}'::jsonb
              AND (details_json IS NULL OR details_json = '{}'::jsonb);
        END IF;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 7. Performance & Query Indexes (All The Details, Live Graph, Audit, Auth)
-- ---------------------------------------------------------------------------
CREATE UNIQUE INDEX IF NOT EXISTS uq_participations_active_student_game
    ON participations(student_id, game_id)
    WHERE is_valid = TRUE;
-- ---------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_colleges_cc_code ON colleges(cc_code);
CREATE INDEX IF NOT EXISTS idx_cc_codes_active ON cc_codes(is_active);
CREATE INDEX IF NOT EXISTS idx_cc_codes_created_by ON cc_codes(created_by);
CREATE INDEX IF NOT EXISTS idx_users_role_active ON users(role, is_active);
CREATE INDEX IF NOT EXISTS idx_users_college_id ON users(college_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_static_qr_code
    ON users(static_qr_code)
    WHERE static_qr_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_volunteer_assignments_game ON volunteer_game_assignments(game_id);

-- All The Details filters & Live Graph aggregation indexes
CREATE INDEX IF NOT EXISTS idx_participations_game_id ON participations (game_id);
CREATE INDEX IF NOT EXISTS idx_participations_valid_game_created
    ON participations(is_valid, game_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_valid_student_points
    ON participations(is_valid, student_id, points);
CREATE INDEX IF NOT EXISTS idx_participations_volunteer_created
    ON participations(volunteer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_created_at
    ON participations(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_participations_idempotency
    ON participations(idempotency_key);
CREATE INDEX IF NOT EXISTS idx_participations_voided_by
    ON participations(voided_by);
CREATE INDEX IF NOT EXISTS idx_participations_student_valid_created
    ON participations(student_id, is_valid, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_score_adjustments_participation
    ON score_adjustments(participation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_score_adjustments_actor_id
    ON score_adjustments(actor_id);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_volunteer_scanned
    ON qr_scan_events(volunteer_id, scanned_at DESC);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_student
    ON qr_scan_events(student_id, scanned_at DESC);
CREATE INDEX IF NOT EXISTS idx_qr_scan_events_game_id
    ON qr_scan_events(game_id);

CREATE INDEX IF NOT EXISTS idx_otp_challenges_target_purpose
    ON otp_challenges(target, purpose, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_otp_challenges_expires_at
    ON otp_challenges(expires_at);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_pow_used_challenges_expires_at
    ON pow_used_challenges(expires_at);
CREATE INDEX IF NOT EXISTS idx_idempotency_keys_expires_at ON idempotency_keys(expires_at);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor_created ON audit_logs(actor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action_created ON audit_logs(action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_system_state_updated_by ON system_state(updated_by);
CREATE INDEX IF NOT EXISTS idx_reset_snapshots_executed_by ON reset_snapshots(executed_by);

-- Functional expression indexes matching auth.py case-insensitive lookups
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users (LOWER(email));
CREATE INDEX IF NOT EXISTS idx_cc_codes_code_upper ON cc_codes (UPPER(code));
CREATE INDEX IF NOT EXISTS idx_colleges_name_lower_btrim ON colleges (LOWER(BTRIM(name)));

-- ---------------------------------------------------------------------------
-- 8. DB-Level Immutability Triggers (audit_logs & score_adjustments)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION prevent_immutable_table_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Table % is immutable: % is not permitted', TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'trg_audit_logs_immutable'
          AND tgrelid = 'audit_logs'::regclass
    ) THEN
        CREATE TRIGGER trg_audit_logs_immutable
            BEFORE UPDATE OR DELETE ON audit_logs
            FOR EACH ROW
            EXECUTE FUNCTION prevent_immutable_table_mutation();
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'trg_score_adjustments_immutable'
          AND tgrelid = 'score_adjustments'::regclass
    ) THEN
        CREATE TRIGGER trg_score_adjustments_immutable
            BEFORE UPDATE OR DELETE ON score_adjustments
            FOR EACH ROW
            EXECUTE FUNCTION prevent_immutable_table_mutation();
    END IF;
END $$;
