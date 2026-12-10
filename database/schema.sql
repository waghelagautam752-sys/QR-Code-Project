-- ENVISION — Inter-College Competition Platform
-- Normalized PostgreSQL Database Schema

CREATE TABLE IF NOT EXISTS colleges (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL UNIQUE,
    code VARCHAR(32) NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    full_name VARCHAR(255) NOT NULL,
    password_hash TEXT NOT NULL,
    role VARCHAR(32) NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
    college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
    qr_token VARCHAR(128) UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_student_college CHECK (
        (role = 'student' AND college_id IS NOT NULL AND qr_token IS NOT NULL)
        OR (role IN ('volunteer', 'admin'))
    )
);

CREATE TABLE IF NOT EXISTS games (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    category VARCHAR(100) NOT NULL DEFAULT 'General',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS volunteer_game_assignments (
    id SERIAL PRIMARY KEY,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_volunteer_game UNIQUE (volunteer_id, game_id)
);

CREATE TABLE IF NOT EXISTS participations (
    id SERIAL PRIMARY KEY,
    student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    result VARCHAR(32) NOT NULL CHECK (result IN ('winner', 'participant')),
    points INTEGER NOT NULL CHECK (points IN (5, 10)),
    is_valid BOOLEAN NOT NULL DEFAULT TRUE,
    idempotency_key VARCHAR(128) NOT NULL UNIQUE,
    notes TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_student_game UNIQUE (student_id, game_id),
    CONSTRAINT chk_result_points CHECK (
        (result = 'winner' AND points = 10) OR
        (result = 'participant' AND points = 5)
    )
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id SERIAL PRIMARY KEY,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action VARCHAR(64) NOT NULL,
    entity_type VARCHAR(64) NOT NULL,
    entity_id INTEGER,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for performance and authoritative college aggregation
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
CREATE INDEX IF NOT EXISTS idx_users_college_id ON users(college_id);
CREATE INDEX IF NOT EXISTS idx_users_qr_token ON users(qr_token);
CREATE INDEX IF NOT EXISTS idx_volunteer_assignments_volunteer ON volunteer_game_assignments(volunteer_id);
CREATE INDEX IF NOT EXISTS idx_participations_student ON participations(student_id);
CREATE INDEX IF NOT EXISTS idx_participations_game ON participations(game_id);
CREATE INDEX IF NOT EXISTS idx_participations_valid ON participations(is_valid);
CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC);
