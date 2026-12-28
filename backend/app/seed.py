"""Deterministic, race-safe idempotent database seeding for Envision."""

import json
import secrets
from typing import Any, Optional

from .config import Settings, get_settings
from .db import DBConnection, Database
from .security import hash_password

DEFAULT_COLLEGES: tuple[tuple[str, str, str], ...] = (
    ("Apex Institute of Technology", "AIT", "AIT-CC01"),
    ("Beacon Engineering College", "BEC", "BEC-CC01"),
    ("Crestview University", "CRU", "CRU-CC01"),
)

DEFAULT_GAMES: tuple[tuple[str, str, str, int, int], ...] = (
    ("Code Sprint", "Tech", "Algorithmic problem-solving challenge", 10, 5),
    ("Robo Maze", "Engineering", "Autonomous navigation and maze challenge", 10, 5),
    ("Quiz Bowl", "Academics", "General and technology quiz championship", 10, 5),
    ("Design Blitz", "Design", "Rapid UI/UX and product design sprint", 10, 5),
)

DEFAULT_AUDIT_MODE: dict[str, bool] = {
    "enabled": False,
    "read_only_freeze": False,
}

DEMO_VOLUNTEERS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "volunteer1@envision.edu",
        "Rohan Verma (Tech & Robotics Volunteer)",
        "ENV-VOL-1001",
        ("Code Sprint", "Robo Maze"),
    ),
    (
        "volunteer2@envision.edu",
        "Ananya Iyer (Quiz & Design Volunteer)",
        "ENV-VOL-2001",
        ("Quiz Bowl", "Design Blitz"),
    ),
)

DEMO_STUDENTS: tuple[tuple[str, str, str, str], ...] = (
    ("aarav@ait.edu", "Aarav Sharma", "AIT", "ENV-AIT-1001"),
    ("diya@ait.edu", "Diya Patel", "AIT", "ENV-AIT-1002"),
    ("kabir@bec.edu", "Kabir Mehta", "BEC", "ENV-BEC-2001"),
    ("sana@bec.edu", "Sana Khan", "BEC", "ENV-BEC-2002"),
    ("vikram@cru.edu", "Vikram Rao", "CRU", "ENV-CRU-3001"),
)


def generate_qr_secret() -> str:
    """Generate a 32-byte (64-hex-char) cryptographic per-user QR HMAC secret."""
    return secrets.token_hex(32)


def generate_static_qr_code(prefix: str = "USR") -> str:
    """Generate a unique human-readable static QR fallback code (ENV-<PREFIX>-<HEX>)."""
    clean_prefix = "".join(ch for ch in prefix.upper() if ch.isalnum())[:6] or "USR"
    return f"ENV-{clean_prefix}-{secrets.token_hex(8).upper()}"


def _bool_param(conn: DBConnection, value: bool) -> Any:
    return bool(value) if conn.backend == "postgres" else (1 if value else 0)


def _table_exists(conn: DBConnection, table: str) -> bool:
    if conn.backend == "postgres":
        row = conn.fetchone("SELECT to_regclass(?) AS reg", (f"public.{table}",))
        return row is not None and row.get("reg") is not None
    row = conn.fetchone(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    return row is not None


def _table_columns(conn: DBConnection, table: str) -> set[str]:
    if conn.backend == "postgres":
        rows = conn.fetchall(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
            """,
            (table,),
        )
        return {str(r["column_name"]) for r in rows}
    rows = conn.fetchall(f"PRAGMA table_info({table})")
    return {str(r["name"]) for r in rows}


def _insert_ignore(
    conn: DBConnection,
    table: str,
    columns: list[str],
    params: tuple[Any, ...],
) -> None:
    cols_sql = ", ".join(columns)
    placeholders = ", ".join(["?"] * len(columns))
    if conn.backend == "postgres":
        sql = f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"
    else:
        sql = f"INSERT OR IGNORE INTO {table} ({cols_sql}) VALUES ({placeholders})"
    conn.execute(sql, params)


def _seed_colleges_and_cc_codes(conn: DBConnection) -> dict[str, int]:
    college_cols = _table_columns(conn, "colleges")
    for name, code, cc_code in DEFAULT_COLLEGES:
        cols = ["name", "code"]
        vals: list[Any] = [name, code]
        if "cc_code" in college_cols:
            cols.append("cc_code")
            vals.append(cc_code)
        if "is_custom" in college_cols:
            cols.append("is_custom")
            vals.append(_bool_param(conn, False))
        if "approved" in college_cols:
            cols.append("approved")
            vals.append(_bool_param(conn, True))
        _insert_ignore(conn, "colleges", cols, tuple(vals))

    if _table_exists(conn, "cc_codes"):
        cc_cols = _table_columns(conn, "cc_codes")
        for name, _code, cc_code in DEFAULT_COLLEGES:
            cols = ["code", "college_name"]
            vals = [cc_code, name]
            if "is_active" in cc_cols:
                cols.append("is_active")
                vals.append(_bool_param(conn, True))
            _insert_ignore(conn, "cc_codes", cols, tuple(vals))

    rows = conn.fetchall(
        "SELECT id, code FROM colleges WHERE code IN (?, ?, ?)",
        tuple(code for _, code, _ in DEFAULT_COLLEGES),
    )
    return {str(r["code"]): int(r["id"]) for r in rows}


def _seed_games(conn: DBConnection) -> dict[str, int]:
    game_cols = _table_columns(conn, "games")
    for name, category, description, winner_pts, participant_pts in DEFAULT_GAMES:
        cols = ["name", "category", "description"]
        vals: list[Any] = [name, category, description]
        if "winner_points" in game_cols:
            cols.append("winner_points")
            vals.append(winner_pts)
        if "participant_points" in game_cols:
            cols.append("participant_points")
            vals.append(participant_pts)
        if "is_active" in game_cols:
            cols.append("is_active")
            vals.append(_bool_param(conn, True))
        _insert_ignore(conn, "games", cols, tuple(vals))

    rows = conn.fetchall(
        "SELECT id, name FROM games WHERE name IN (?, ?, ?, ?)",
        tuple(name for name, *_ in DEFAULT_GAMES),
    )
    return {str(r["name"]): int(r["id"]) for r in rows}


def _seed_system_state(conn: DBConnection) -> None:
    if not _table_exists(conn, "system_state"):
        return
    state_cols = _table_columns(conn, "system_state")
    value_col = "value_json" if "value_json" in state_cols else "value"
    _insert_ignore(
        conn,
        "system_state",
        ["key", value_col],
        ("audit_mode", json.dumps(DEFAULT_AUDIT_MODE, separators=(",", ":"))),
    )


def _insert_user_idempotent(
    conn: DBConnection,
    user_cols: set[str],
    *,
    email: str,
    full_name: str,
    password_hash: str,
    role: str,
    college_id: Optional[int],
    static_qr_code: str,
    legacy_qr_token: Optional[str],
) -> Optional[int]:
    cols = ["email", "full_name", "password_hash", "role", "college_id"]
    vals: list[Any] = [email, full_name, password_hash, role, college_id]

    if "qr_secret" in user_cols:
        cols.append("qr_secret")
        vals.append(generate_qr_secret())
    if "static_qr_code" in user_cols:
        cols.append("static_qr_code")
        vals.append(static_qr_code)
    if "qr_token" in user_cols:
        cols.append("qr_token")
        vals.append(legacy_qr_token)
    if "is_active" in user_cols:
        cols.append("is_active")
        vals.append(_bool_param(conn, True))

    _insert_ignore(conn, "users", cols, tuple(vals))
    row = conn.fetchone("SELECT id FROM users WHERE email = ?", (email,))
    return int(row["id"]) if row is not None else None


def _resolve_admin_password(cfg: Settings) -> str:
    raw = cfg.admin_password.strip()
    if cfg.is_prod:
        if not raw:
            raise ValueError(
                "ENVISION_ADMIN_PASSWORD must be set in production to seed the root admin"
            )
        return raw
    return raw or "Envision@2026"


def _seed_root_admin(conn: DBConnection, cfg: Settings, user_cols: set[str]) -> None:
    existing = conn.fetchone("SELECT id FROM users WHERE email = ?", ("admin@envision.edu",))
    if existing is not None:
        return

    admin_pw = _resolve_admin_password(cfg)
    _insert_user_idempotent(
        conn,
        user_cols,
        email="admin@envision.edu",
        full_name="Gautam",
        password_hash=hash_password(admin_pw),
        role="admin",
        college_id=None,
        static_qr_code="ENV-ADM-0001",
        legacy_qr_token=None,
    )


def _seed_demo_users_in_tx(
    conn: DBConnection,
    cfg: Settings,
    college_ids: dict[str, int],
    game_ids: dict[str, int],
    user_cols: set[str],
) -> None:
    if cfg.is_prod:
        raise ValueError("Demo users cannot be seeded in production")

    demo_emails = [v[0] for v in DEMO_VOLUNTEERS] + [s[0] for s in DEMO_STUDENTS]
    placeholders = ", ".join(["?"] * len(demo_emails))
    existing_rows = conn.fetchall(
        f"SELECT email FROM users WHERE email IN ({placeholders})",
        tuple(demo_emails),
    )
    existing_emails = {str(r["email"]) for r in existing_rows}

    pw_hash: Optional[str] = None
    if len(existing_emails) < len(demo_emails):
        pw_hash = hash_password("Envision@2026")

    for email, full_name, static_code, assigned_games in DEMO_VOLUNTEERS:
        if email not in existing_emails:
            vol_id = _insert_user_idempotent(
                conn,
                user_cols,
                email=email,
                full_name=full_name,
                password_hash=pw_hash or hash_password("Envision@2026"),
                role="volunteer",
                college_id=None,
                static_qr_code=static_code,
                legacy_qr_token=None,
            )
        else:
            row = conn.fetchone("SELECT id FROM users WHERE email = ?", (email,))
            vol_id = int(row["id"]) if row is not None else None

        if vol_id is not None:
            for game_name in assigned_games:
                gid = game_ids.get(game_name)
                if gid is not None:
                    _insert_ignore(
                        conn,
                        "volunteer_game_assignments",
                        ["volunteer_id", "game_id"],
                        (vol_id, gid),
                    )

    for email, full_name, college_code, static_code in DEMO_STUDENTS:
        if email in existing_emails:
            continue
        cid = college_ids.get(college_code)
        if cid is None:
            continue
        _insert_user_idempotent(
            conn,
            user_cols,
            email=email,
            full_name=full_name,
            password_hash=pw_hash or hash_password("Envision@2026"),
            role="student",
            college_id=cid,
            static_qr_code=static_code,
            legacy_qr_token=static_code,
        )


def seed_defaults(
    db: Database,
    settings: Optional[Settings] = None,
    *,
    seed_demo_users: bool = False,
) -> None:
    """Idempotently seed default colleges, CC codes, games, system_state, and root admin.

    When `seed_demo_users=True` (dev/test only), also seeds demo volunteers and students.
    """
    cfg = settings or get_settings()
    if seed_demo_users and cfg.is_prod:
        raise ValueError("Demo users cannot be seeded in production")

    with db.transaction() as conn:
        college_ids = _seed_colleges_and_cc_codes(conn)
        game_ids = _seed_games(conn)
        _seed_system_state(conn)
        user_cols = _table_columns(conn, "users")
        _seed_root_admin(conn, cfg, user_cols)
        if seed_demo_users:
            _seed_demo_users_in_tx(conn, cfg, college_ids, game_ids, user_cols)


def seed_demo_users(db: Database, settings: Optional[Settings] = None) -> None:
    """Explicit helper to seed demo volunteers and students in dev/test environments."""
    seed_defaults(db, settings=settings, seed_demo_users=True)


def seed_demo_data(
    db: Database,
    settings: Optional[Settings] = None,
    seed_demo_users: Optional[bool] = None,
) -> None:
    """Seed defaults idempotently; seeds demo users in dev/test when enabled."""
    cfg = settings or get_settings()
    if seed_demo_users is None:
        should_seed_demo = not cfg.is_prod
    else:
        if seed_demo_users and cfg.is_prod:
            raise ValueError("Demo users cannot be seeded in production")
        should_seed_demo = seed_demo_users

    seed_defaults(db, settings=cfg, seed_demo_users=should_seed_demo)
