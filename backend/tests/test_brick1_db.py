"""Brick 1 Gate Tests: Schema, SQLite WAL parity, concurrency, triggers, and seeding."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading

import pytest

from backend.app.config import Settings, get_settings
from backend.app.db import (
    Database,
    DatabaseError,
    DuplicateRecordError,
    IntegrityConstraintError,
)
from backend.app.seed import (
    DEFAULT_COLLEGES,
    DEFAULT_GAMES,
    DEMO_STUDENTS,
    DEMO_VOLUNTEERS,
    seed_defaults,
    seed_demo_data,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
SCHEMA_SQL_PATH = ROOT_DIR / "database" / "schema.sql"

EXPECTED_TABLES = frozenset(
    {
        "schema_migrations",
        "colleges",
        "users",
        "cc_codes",
        "games",
        "volunteer_game_assignments",
        "participations",
        "score_adjustments",
        "qr_scan_events",
        "otp_challenges",
        "sessions",
        "idempotency_keys",
        "audit_logs",
        "system_state",
        "reset_snapshots",
    }
)


def test_sqlite_wal_pragmas_and_expected_tables(temp_db: Database) -> None:
    """SQLite temp DB must enable WAL mode, foreign keys, busy_timeout, and all tables."""
    with temp_db.connection() as conn:
        journal = conn.fetchone("PRAGMA journal_mode;")
        fk = conn.fetchone("PRAGMA foreign_keys;")
        busy = conn.fetchone("PRAGMA busy_timeout;")
        tables = conn.fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )

    assert journal is not None and str(journal["journal_mode"]).lower() == "wal"
    assert fk is not None and int(fk["foreign_keys"]) == 1
    assert busy is not None and int(busy["timeout"]) == 5000

    found_tables = {str(row["name"]) for row in tables}
    assert EXPECTED_TABLES.issubset(found_tables)
    assert temp_db.health_check() == {"status": "ok", "storage": "sqlite-wal"}


def test_schema_sql_parity_with_sqlite_schema() -> None:
    """PostgreSQL `database/schema.sql` must declare all Brick 1 tables, triggers, and partial index."""
    assert SCHEMA_SQL_PATH.is_file()
    sql_text = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql_text
    assert "uq_participations_active_student_game" in sql_text
    assert "WHERE is_valid = TRUE" in sql_text
    assert "ADD COLUMN IF NOT EXISTS cc_code" in sql_text
    assert "ADD COLUMN IF NOT EXISTS static_qr_code" in sql_text
    assert "ADD COLUMN IF NOT EXISTS details_json" in sql_text
    assert "DROP CONSTRAINT IF EXISTS uq_student_game" in sql_text
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_static_qr_code" in sql_text
    assert "WHERE static_qr_code IS NOT NULL" in sql_text
    assert "trg_audit_logs_immutable" in sql_text
    assert "trg_score_adjustments_immutable" in sql_text


def test_schema_init_and_idempotent_remigration(db_factory) -> None:
    """`init_schema()` and `migrate()` must track `schema_migrations` idempotently."""
    db = db_factory("migrations_test.db")

    db.init_schema()
    db.init_schema()  # repeat call must be a no-op

    applied = db.get_applied_migrations()
    assert len(applied) == 1
    assert applied[0]["version"] == "0001_initial_schema"
    assert len(applied[0]["checksum"]) == 64

    # Re-running migrate with no pending migrations returns empty list
    assert db.migrate() == []

    custom_migrations = [
        (
            "0002_probe_table",
            "Create probe table for Brick 1 migration test",
            "CREATE TABLE IF NOT EXISTS _brick1_probe (id INTEGER PRIMARY KEY, label TEXT NOT NULL);",
        )
    ]

    first_run = db.migrate(migrations=custom_migrations)
    second_run = db.migrate(migrations=custom_migrations)

    assert first_run == ["0002_probe_table"]
    assert second_run == []

    versions = [row["version"] for row in db.get_applied_migrations()]
    assert versions == ["0001_initial_schema", "0002_probe_table"]


def test_concurrent_init_schema_is_safe(db_factory) -> None:
    """Concurrent `init_schema()` calls across threads must not fail or duplicate migration rows."""
    db = db_factory("concurrent_init.db")
    workers = 6
    barrier = threading.Barrier(workers)

    def _init_worker() -> None:
        barrier.wait(timeout=5.0)
        db.init_schema()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_init_worker) for _ in range(workers)]
        for fut in futures:
            fut.result()

    applied = db.get_applied_migrations()
    assert [row["version"] for row in applied] == ["0001_initial_schema"]


def test_seed_idempotency_under_concurrent_threads(temp_db: Database, test_settings: Settings) -> None:
    """Concurrent seed calls must be race-safe (no TOCTOU duplicate crash or duplicate rows)."""
    workers = 8
    barrier = threading.Barrier(workers)

    def _seed_worker(idx: int) -> None:
        barrier.wait(timeout=5.0)
        if idx % 2 == 0:
            seed_defaults(temp_db, settings=test_settings, seed_demo_users=True)
        else:
            seed_demo_data(temp_db, settings=test_settings, seed_demo_users=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_seed_worker, i) for i in range(workers)]
        for fut in futures:
            fut.result()

    # Re-run sequentially to verify post-seed stability
    seed_defaults(temp_db, settings=test_settings, seed_demo_users=True)

    with temp_db.connection() as conn:
        colleges_cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM colleges")["cnt"]
        cc_cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM cc_codes")["cnt"]
        games_cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM games")["cnt"]
        users_cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM users")["cnt"]
        assign_cnt = conn.fetchone("SELECT COUNT(*) AS cnt FROM volunteer_game_assignments")["cnt"]
        audit_mode = conn.fetchone("SELECT value_json FROM system_state WHERE key = 'audit_mode'")

    expected_users = 1 + len(DEMO_VOLUNTEERS) + len(DEMO_STUDENTS)
    expected_assignments = sum(len(v[3]) for v in DEMO_VOLUNTEERS)

    assert colleges_cnt == len(DEFAULT_COLLEGES)
    assert cc_cnt == len(DEFAULT_COLLEGES)
    assert games_cnt == len(DEFAULT_GAMES)
    assert users_cnt == expected_users
    assert assign_cnt == expected_assignments
    assert audit_mode is not None
    assert '"read_only_freeze":false' in audit_mode["value_json"]


def test_immutability_triggers_on_audit_logs_and_score_adjustments(seeded_db: Database) -> None:
    """UPDATE and DELETE on `audit_logs` and `score_adjustments` must raise DatabaseError/IntegrityError."""
    with seeded_db.transaction() as conn:
        student = conn.fetchone("SELECT id FROM users WHERE email = ?", ("aarav@ait.edu",))
        volunteer = conn.fetchone("SELECT id FROM users WHERE email = ?", ("volunteer1@envision.edu",))
        admin = conn.fetchone("SELECT id FROM users WHERE email = ?", ("admin@envision.edu",))
        game = conn.fetchone("SELECT id, participant_points FROM games WHERE name = ?", ("Code Sprint",))
        assert student and volunteer and admin and game

        audit_id = conn.insert_and_get_id(
            """
            INSERT INTO audit_logs (
                request_id, actor_id, actor_role, action, entity_type, entity_id, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("req_test_1", admin["id"], "admin", "SEED_VERIFY", "system", "1", "success"),
        )

        part_id = conn.insert_and_get_id(
            """
            INSERT INTO participations (
                student_id, game_id, volunteer_id, result, points, is_valid
            ) VALUES (?, ?, ?, 'participant', ?, 1)
            """,
            (student["id"], game["id"], volunteer["id"], game["participant_points"]),
        )

        adj_id = conn.insert_and_get_id(
            """
            INSERT INTO score_adjustments (
                participation_id, actor_id, action_type,
                prev_result, new_result, prev_points, new_points,
                prev_valid, new_valid, reason
            ) VALUES (?, ?, 'VERIFY', 'participant', 'participant', 5, 5, 1, 1, 'Verified by admin')
            """,
            (part_id, admin["id"]),
        )

    # audit_logs UPDATE & DELETE must be blocked
    with pytest.raises(IntegrityConstraintError) as upd_audit_exc:
        with seeded_db.transaction() as conn:
            conn.execute("UPDATE audit_logs SET outcome = 'tampered' WHERE id = ?", (audit_id,))
    assert isinstance(upd_audit_exc.value, DatabaseError)
    assert isinstance(upd_audit_exc.value.__cause__, sqlite3.IntegrityError)

    with pytest.raises(IntegrityConstraintError) as del_audit_exc:
        with seeded_db.transaction() as conn:
            conn.execute("DELETE FROM audit_logs WHERE id = ?", (audit_id,))
    assert isinstance(del_audit_exc.value, DatabaseError)
    assert isinstance(del_audit_exc.value.__cause__, sqlite3.IntegrityError)

    # score_adjustments UPDATE & DELETE must be blocked
    with pytest.raises(IntegrityConstraintError) as upd_adj_exc:
        with seeded_db.transaction() as conn:
            conn.execute("UPDATE score_adjustments SET reason = 'tampered' WHERE id = ?", (adj_id,))
    assert isinstance(upd_adj_exc.value, DatabaseError)
    assert isinstance(upd_adj_exc.value.__cause__, sqlite3.IntegrityError)

    with pytest.raises(IntegrityConstraintError) as del_adj_exc:
        with seeded_db.transaction() as conn:
            conn.execute("DELETE FROM score_adjustments WHERE id = ?", (adj_id,))
    assert isinstance(del_adj_exc.value, DatabaseError)
    assert isinstance(del_adj_exc.value.__cause__, sqlite3.IntegrityError)

    # Verify original rows remained intact
    with seeded_db.connection() as conn:
        audit_row = conn.fetchone("SELECT outcome FROM audit_logs WHERE id = ?", (audit_id,))
        adj_row = conn.fetchone("SELECT reason FROM score_adjustments WHERE id = ?", (adj_id,))
    assert audit_row == {"outcome": "success"}
    assert adj_row == {"reason": "Verified by admin"}


def test_participations_partial_unique_index_concurrent_and_reparticipation(seeded_db: Database) -> None:
    """Partial unique index enforces 1 active record per (student, game) and allows re-entry after void."""
    with seeded_db.connection() as conn:
        student_id = conn.fetchone("SELECT id FROM users WHERE email = ?", ("diya@ait.edu",))["id"]
        volunteer_id = conn.fetchone("SELECT id FROM users WHERE email = ?", ("volunteer1@envision.edu",))["id"]
        admin_id = conn.fetchone("SELECT id FROM users WHERE email = ?", ("admin@envision.edu",))["id"]
        game = conn.fetchone("SELECT id, winner_points, participant_points FROM games WHERE name = ?", ("Code Sprint",))
        game_id = game["id"]

    barrier = threading.Barrier(2)

    def _insert_participation(idx: int) -> int:
        barrier.wait(timeout=5.0)
        with seeded_db.transaction() as conn:
            return conn.insert_and_get_id(
                """
                INSERT INTO participations (
                    student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key
                ) VALUES (?, ?, ?, 'participant', ?, 1, ?)
                """,
                (student_id, game_id, volunteer_id, game["participant_points"], f"race-{idx}"),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_insert_participation, i) for i in range(2)]
        successes: list[int] = []
        duplicates: list[DuplicateRecordError] = []
        for fut in futures:
            try:
                successes.append(fut.result())
            except DuplicateRecordError as exc:
                duplicates.append(exc)

    assert len(successes) == 1
    assert len(duplicates) == 1
    first_participation_id = successes[0]

    # Void the erroneous participation (`is_valid = 0`, `voided_at` set)
    with seeded_db.transaction() as conn:
        conn.execute(
            """
            UPDATE participations
               SET is_valid = 0,
                   voided_at = datetime('now'),
                   voided_by = ?,
                   updated_at = datetime('now')
             WHERE id = ?
            """,
            (admin_id, first_participation_id),
        )

    # New valid participation for the same (student_id, game_id) MUST now succeed
    with seeded_db.transaction() as conn:
        second_participation_id = conn.insert_and_get_id(
            """
            INSERT INTO participations (
                student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key
            ) VALUES (?, ?, ?, 'winner', ?, 1, 'reparticipation-1')
            """,
            (student_id, game_id, volunteer_id, game["winner_points"]),
        )

    assert second_participation_id != first_participation_id

    # A subsequent duplicate active insert while the second record is valid must still fail
    with pytest.raises(DuplicateRecordError):
        with seeded_db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO participations (
                    student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key
                ) VALUES (?, ?, ?, 'participant', ?, 1, 'reparticipation-dup')
                """,
                (student_id, game_id, volunteer_id, game["participant_points"]),
            )

    with seeded_db.connection() as conn:
        rows = conn.fetchall(
            "SELECT id, is_valid, voided_at, result, points FROM participations WHERE student_id = ? AND game_id = ? ORDER BY id ASC",
            (student_id, game_id),
        )

    assert len(rows) == 2
    assert rows[0]["id"] == first_participation_id
    assert rows[0]["is_valid"] == 0
    assert rows[0]["voided_at"] is not None
    assert rows[1]["id"] == second_participation_id
    assert rows[1]["is_valid"] == 1
    assert rows[1]["voided_at"] is None
    assert rows[1]["result"] == "winner"
    assert rows[1]["points"] == game["winner_points"]


def test_config_challenges_disabled_in_tests_and_prod_guard(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests disable Turnstile/PoW by default unless overridden; prod rejects weak secrets/bypass."""
    assert test_settings.environment == "test"
    assert test_settings.disable_challenge_for_tests is True
    assert get_settings().disable_challenge_for_tests is True

    monkeypatch.setenv("DISABLE_CHALLENGE_FOR_TESTS", "false")
    assert get_settings().disable_challenge_for_tests is False

    # Neon.tech PostgreSQL parity defaults ($0.00 tier bounds)
    pg_settings = Settings(
        environment="prod",
        database_url="postgresql://user:supersecret@ep-cool-pooler.us-east-2.aws.neon.tech/envision",
        jwt_secret="prod-jwt-secret-strong-32chars-minimum",
        qr_hmac_secret="prod-qr-secret-strong-32chars-minimum",
        disable_challenge_for_tests=False,
    )
    assert "sslmode=require" in pg_settings.database_url
    assert "***" in pg_settings.redacted_database_url
    assert "supersecret" not in pg_settings.redacted_database_url
    assert pg_settings.db_pool_min_size == 1
    assert pg_settings.db_pool_max_size == 5
    assert pg_settings.db_statement_timeout_ms == 5000

    with pytest.raises(ValueError):
        Settings(
            environment="prod",
            jwt_secret="short",
            qr_hmac_secret="prod-qr-secret-strong-32chars-minimum",
        )
    with pytest.raises(ValueError):
        Settings(
            environment="prod",
            jwt_secret="prod-jwt-secret-strong-32chars-minimum",
            qr_hmac_secret="prod-qr-secret-strong-32chars-minimum",
            disable_challenge_for_tests=True,
        )


def test_legacy_sqlite_migration_and_app_startup(tmp_path: Path) -> None:
    """Legacy pre-rebuild SQLite DB must migrate cleanly, rebuild users/participations, backfill data, and boot create_app()."""
    from fastapi.testclient import TestClient
    from backend.app.main import create_app

    legacy_path = tmp_path / "legacy_envision.db"
    raw = sqlite3.connect(str(legacy_path))
    try:
        raw.executescript(
            """
            CREATE TABLE colleges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                code TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('student', 'volunteer', 'admin')),
                college_id INTEGER REFERENCES colleges(id) ON DELETE RESTRICT,
                qr_token TEXT UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                CHECK (
                    (role = 'student' AND college_id IS NOT NULL AND qr_token IS NOT NULL)
                    OR (role IN ('volunteer', 'admin'))
                )
            );

            CREATE TABLE games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'General',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE volunteer_game_assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                assigned_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE (volunteer_id, game_id)
            );

            CREATE TABLE participations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
                volunteer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                result TEXT NOT NULL CHECK (result IN ('winner', 'participant')),
                points INTEGER NOT NULL CHECK (points IN (5, 10)),
                is_valid INTEGER NOT NULL DEFAULT 1,
                idempotency_key TEXT NOT NULL UNIQUE,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE (student_id, game_id),
                CHECK (
                    (result = 'winner' AND points = 10) OR
                    (result = 'participant' AND points = 5)
                )
            );

            CREATE TABLE audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                details TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            INSERT INTO colleges (name, code, created_at)
            VALUES ('Legacy Tech', 'LEG', '2025-11-01 10:00:00');

            INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token, is_active, created_at)
            VALUES
                ('legacy.student@leg.edu', 'Legacy Student', 'hash-s', 'student', 1, 'ENV-LEG-0001', 1, '2025-11-01 10:01:00'),
                ('legacy.vol@leg.edu', 'Legacy Volunteer', 'hash-v', 'volunteer', NULL, NULL, 1, '2025-11-01 10:02:00'),
                ('legacy.admin@leg.edu', 'Legacy Admin', 'hash-a', 'admin', NULL, NULL, 1, '2025-11-01 10:03:00');

            INSERT INTO games (name, description, category, is_active, created_at)
            VALUES ('Legacy Chess', 'Classic tournament', 'Strategy', 1, '2025-11-01 10:04:00');

            INSERT INTO volunteer_game_assignments (volunteer_id, game_id)
            VALUES (2, 1);

            INSERT INTO participations (student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key, notes)
            VALUES (1, 1, 2, 'participant', 5, 1, 'legacy-idem-1', 'first run');

            INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, details)
            VALUES
                (3, 'LEGACY_SCORE', 'participation', 1, '{"legacy":true,"note":"before rebuild"}'),
                (3, 'LEGACY_EMPTY', 'system', 1, '{}');
            """
        )
        raw.commit()
    finally:
        raw.close()

    legacy_settings = Settings(
        environment="test",
        database_url=f"sqlite:///{legacy_path}",
        redis_url="",
        jwt_secret="test-jwt-secret-key-for-legacy-migration-32chars",
        qr_hmac_secret="test-qr-hmac-secret-for-legacy-migration-32",
        turnstile_secret_key="",
        turnstile_site_key="",
        disable_challenge_for_tests=True,
        otp_provider="dev",
        rate_limit_requests=1000,
    )

    db = Database(legacy_settings.database_url)
    try:
        db.init_schema()
        db.init_schema()  # repeat call must succeed even after triggers and backfills
        seed_defaults(db, settings=legacy_settings, seed_demo_users=True)
        seed_defaults(db, settings=legacy_settings, seed_demo_users=True)

        with db.connection() as conn:
            college_cols = {str(r["name"]) for r in conn.fetchall("PRAGMA table_info(colleges)")}
            user_cols = {str(r["name"]) for r in conn.fetchall("PRAGMA table_info(users)")}
            game_cols = {str(r["name"]) for r in conn.fetchall("PRAGMA table_info(games)")}
            part_cols = {str(r["name"]) for r in conn.fetchall("PRAGMA table_info(participations)")}
            audit_cols = {str(r["name"]) for r in conn.fetchall("PRAGMA table_info(audit_logs)")}

            assert {"cc_code", "is_custom", "approved"}.issubset(college_cols)
            assert {
                "custom_college_name",
                "custom_cc_name",
                "qr_secret",
                "static_qr_code",
                "totp_secret",
                "updated_at",
            }.issubset(user_cols)
            assert {"winner_points", "participant_points"}.issubset(game_cols)
            assert {"voided_at", "voided_by"}.issubset(part_cols)
            assert {
                "request_id",
                "actor_role",
                "outcome",
                "reason_code",
                "ip_hash",
                "details_json",
            }.issubset(audit_cols)

            # Verify legacy rows and backfills
            legacy_college = conn.fetchone("SELECT is_custom, approved FROM colleges WHERE code = 'LEG'")
            assert legacy_college == {"is_custom": 0, "approved": 1}

            legacy_game = conn.fetchone(
                "SELECT winner_points, participant_points FROM games WHERE name = 'Legacy Chess'"
            )
            assert legacy_game == {"winner_points": 10, "participant_points": 5}

            legacy_student = conn.fetchone(
                "SELECT id, static_qr_code, qr_secret, updated_at FROM users WHERE email = 'legacy.student@leg.edu'"
            )
            assert legacy_student is not None
            assert legacy_student["static_qr_code"] == "ENV-LEG-0001"
            assert legacy_student["qr_secret"] and len(str(legacy_student["qr_secret"])) == 64
            assert legacy_student["updated_at"] == "2025-11-01 10:01:00"

            legacy_vol = conn.fetchone(
                "SELECT static_qr_code, qr_secret FROM users WHERE email = 'legacy.vol@leg.edu'"
            )
            assert legacy_vol is not None
            assert legacy_vol["static_qr_code"] is None
            assert legacy_vol["qr_secret"] and len(str(legacy_vol["qr_secret"])) == 64
            assert legacy_vol["qr_secret"] != legacy_student["qr_secret"]

            # Verify new student inserts without legacy qr_token succeed (old CHECK removed)
            users_ddl = conn.fetchone(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
            )
            assert users_ddl is not None
            assert "qr_token" not in str(users_ddl["sql"]).lower()

            audit_rows = conn.fetchall("SELECT action, details_json FROM audit_logs ORDER BY id ASC")
            assert audit_rows[0] == {
                "action": "LEGACY_SCORE",
                "details_json": '{"legacy":true,"note":"before rebuild"}',
            }
            assert audit_rows[1] == {"action": "LEGACY_EMPTY", "details_json": "{}"}

            # Verify indexes on migrated columns
            college_idx = conn.fetchall("PRAGMA index_list(colleges)")
            assert any(str(r["name"]) == "idx_colleges_cc_code" for r in college_idx)

            user_idx = {str(r["name"]): r for r in conn.fetchall("PRAGMA index_list(users)")}
            assert "idx_users_static_qr_code" in user_idx
            assert int(user_idx["idx_users_static_qr_code"]["unique"]) == 1
            assert int(user_idx["idx_users_static_qr_code"]["partial"]) == 1

            part_idx = conn.fetchall("PRAGMA index_list(participations)")
            part_idx_by_name = {str(r["name"]): r for r in part_idx}
            assert "uq_participations_active_student_game" in part_idx_by_name
            assert int(part_idx_by_name["uq_participations_active_student_game"]["unique"]) == 1
            assert int(part_idx_by_name["uq_participations_active_student_game"]["partial"]) == 1
            for r in part_idx:
                if int(r["unique"]) == 1 and int(r["partial"]) == 0:
                    idx_name = str(r["name"])
                    cols = [
                        str(c["name"])
                        for c in sorted(
                            conn.fetchall(f'PRAGMA index_info("{idx_name}")'),
                            key=lambda c: int(c["seqno"]),
                        )
                    ]
                    assert cols != ["student_id", "game_id"]

            tables = {
                str(r["name"])
                for r in conn.fetchall(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            assert EXPECTED_TABLES.issubset(tables)
            assert conn.fetchall("PRAGMA foreign_key_check;") == []

        # New student insert without qr_token must succeed against migrated legacy DB
        with db.transaction() as conn:
            new_student_id = conn.insert_and_get_id(
                """
                INSERT INTO users (
                    email, full_name, password_hash, role, college_id,
                    custom_college_name, custom_cc_name, qr_secret, static_qr_code, is_active
                ) VALUES ('new.student@leg.edu', 'New Student', 'hash-n', 'student', 1, NULL, NULL, ?, 'ENV-LEG-NEW1', 1)
                """,
                ("a" * 64,),
            )
        assert new_student_id > 0

        # Duplicate non-NULL static_qr_code must be rejected by idx_users_static_qr_code
        with pytest.raises(DuplicateRecordError):
            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO users (email, full_name, password_hash, role, college_id, qr_secret, static_qr_code, is_active)
                    VALUES ('dup.qr@leg.edu', 'Dup QR', 'hash', 'student', 1, ?, 'ENV-LEG-0001', 1)
                    """,
                    ("b" * 64,),
                )

        # Immutability triggers must now protect audit_logs
        with pytest.raises(IntegrityConstraintError):
            with db.transaction() as conn:
                conn.execute("UPDATE audit_logs SET outcome = 'tampered' WHERE id = 1")

        # Voided legacy participation must allow re-participation on rebuilt table
        with db.transaction() as conn:
            conn.execute(
                """
                UPDATE participations
                SET is_valid = 0, voided_at = datetime('now'), voided_by = 3, updated_at = datetime('now')
                WHERE id = 1
                """
            )
            repart_id = conn.insert_and_get_id(
                """
                INSERT INTO participations (
                    student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key
                ) VALUES (1, 1, 2, 'winner', 10, 1, 'repart-after-migration')
                """
            )
        assert repart_id > 1

        # Second active participation for same (student_id, game_id) must still fail
        with pytest.raises(DuplicateRecordError):
            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO participations (
                        student_id, game_id, volunteer_id, result, points, is_valid, idempotency_key
                    ) VALUES (1, 1, 2, 'participant', 5, 1, 'repart-dup')
                    """
                )
    finally:
        db.close()

    # Verify create_app() starts cleanly against the migrated legacy DB
    app = create_app(settings=legacy_settings, seed_on_startup=True, enable_rate_limit=False)
    try:
        with TestClient(app) as client:
            resp = client.get("/api/health")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "ok"
            assert body["database"] == "ok"
            assert body["storage"] == "sqlite-wal"
    finally:
        app_db = getattr(app.state, "db", None)
        if app_db is not None:
            app_db.close()


def test_legacy_postgres_upgrade_columns_statements() -> None:
    """Verify PostgreSQL legacy upgrade emits ADD COLUMN IF NOT EXISTS and safe backfills."""
    from backend.app.db import DBConnection

    executed: list[tuple[str, tuple]] = []

    class _FakePGConn:
        def cursor(self):
            return self

        def execute(self, sql, params=()):
            executed.append((sql.strip(), params))
            norm = " ".join(sql.lower().split())
            if "to_regclass(" in norm:
                self._result = [{"reg": params[0]}]
            elif "information_schema.columns" in norm and params == ("users",):
                self._result = [
                    {"column_name": "qr_token", "data_type": "character varying"},
                    {"column_name": "static_qr_code", "data_type": "character varying"},
                    {"column_name": "qr_secret", "data_type": "character varying"},
                ]
            elif "information_schema.columns" in norm and params == ("audit_logs",):
                self._result = [
                    {"column_name": "details", "data_type": "jsonb"},
                    {"column_name": "details_json", "data_type": "jsonb"},
                ]
            elif "pg_constraint" in norm and "conname in" in norm:
                self._result = [{"conname": "uq_student_game"}, {"conname": "chk_result_points"}]
            elif "pg_constraint" in norm:
                self._result = [{"def": "CHECK ((role = 'student' AND qr_token IS NOT NULL))"}]
            elif "select id from users where qr_secret is null" in norm:
                self._result = [{"id": 7}]
            elif "select 1 as has_rows from audit_logs" in norm:
                self._result = [{"has_rows": 1}]
            else:
                self._result = []

        def fetchone(self):
            return self._result[0] if self._result else None

        def fetchall(self):
            return list(self._result)

    db = object.__new__(Database)
    db.is_postgres = True
    db.backend = "postgres"
    db._upgrade_legacy_columns(DBConnection(_FakePGConn(), "postgres"))

    joined = "\n".join(sql for sql, _ in executed)
    assert "ALTER TABLE colleges ADD COLUMN IF NOT EXISTS cc_code VARCHAR(64);" in joined
    assert "ALTER TABLE users ADD COLUMN IF NOT EXISTS static_qr_code VARCHAR(128);" not in joined
    assert "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret VARCHAR(128);" in joined
    assert "ALTER TABLE games ADD COLUMN IF NOT EXISTS winner_points" in joined
    assert "ALTER TABLE participations ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ;" in joined
    assert "ALTER TABLE participations DROP CONSTRAINT IF EXISTS uq_student_game;" in joined
    assert "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS details_json JSONB NOT NULL DEFAULT '{}'::jsonb;" not in joined
    assert "SET static_qr_code = BTRIM(qr_token)" in joined
    assert any(
        "UPDATE users SET qr_secret = %s WHERE id = %s" in sql and params[1] == 7 and len(params[0]) == 64
        for sql, params in executed
    )
    assert "DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs;" in joined
    assert "SET details_json = details" in joined
