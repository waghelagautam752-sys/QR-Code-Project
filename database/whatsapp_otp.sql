-- Common SQLite/PostgreSQL migration. Apply before enabling WhatsApp OTP.
CREATE TABLE IF NOT EXISTS whatsapp_pacer (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_at DOUBLE PRECISION NOT NULL
);
INSERT INTO whatsapp_pacer (id, next_at) VALUES (1, 0) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS whatsapp_otp (
    id VARCHAR(32) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    request_key VARCHAR(36) NOT NULL,
    recipient VARCHAR(64) NOT NULL,
    phone VARCHAR(16),
    state VARCHAR(16) NOT NULL DEFAULT 'queued',
    delivery VARCHAR(16),
    delivery_rank INTEGER NOT NULL DEFAULT 0,
    superseded INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    guesses INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    queue_until DOUBLE PRECISION NOT NULL,
    due_at DOUBLE PRECISION NOT NULL,
    claimed_at DOUBLE PRECISION,
    expires_at DOUBLE PRECISION,
    verified_at DOUBLE PRECISION,
    UNIQUE (user_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_wa_otp_created ON whatsapp_otp (created_at);
CREATE INDEX IF NOT EXISTS idx_wa_otp_recipient ON whatsapp_otp (recipient, created_at);
CREATE INDEX IF NOT EXISTS idx_wa_otp_user ON whatsapp_otp (user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_wa_otp_due ON whatsapp_otp (state, due_at);
