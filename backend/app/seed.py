"""Demo seed data for local Envision development."""

from .db import Database
from .security import hash_password


def seed_demo_data(db: Database) -> None:
    """Populate initial colleges, games, students, volunteers, and admin if empty."""
    with db.connection() as conn:
        existing = conn.fetchone("SELECT COUNT(*) AS cnt FROM colleges")
        if existing and int(existing["cnt"]) > 0:
            return

    with db.transaction() as conn:
        # Colleges
        colleges = [
            ("Apex Institute of Technology", "AIT"),
            ("Beacon Engineering College", "BEC"),
            ("Crestview University", "CRU"),
        ]
        college_ids: dict[str, int] = {}
        for name, code in colleges:
            cid = conn.insert_and_get_id(
                "INSERT INTO colleges (name, code) VALUES (?, ?)",
                (name, code),
            )
            college_ids[code] = cid

        # Games
        games = [
            ("Football", "5-a-side inter-college football tournament", "Sports"),
            ("Quiz Competition", "General & tech quiz championship", "Academics"),
            ("Code Sprint", "Algorithmic problem-solving challenge", "Tech"),
            ("Robotics Arena", "Autonomous line-follower & bot duel", "Engineering"),
        ]
        game_ids: dict[str, int] = {}
        for name, desc, cat in games:
            gid = conn.insert_and_get_id(
                "INSERT INTO games (name, description, category) VALUES (?, ?, ?)",
                (name, desc, cat),
            )
            game_ids[name] = gid

        pw_hash = hash_password("Envision@2026")

        # Admin
        conn.insert_and_get_id(
            """
            INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
            VALUES (?, ?, ?, 'admin', NULL, NULL)
            """,
            ("admin@envision.edu", "Dr. Maya Nair (Admin)", pw_hash),
        )

        # Volunteers
        vol1_id = conn.insert_and_get_id(
            """
            INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
            VALUES (?, ?, ?, 'volunteer', NULL, NULL)
            """,
            ("volunteer1@envision.edu", "Rohan Verma (Sports & Quiz Volunteer)", pw_hash),
        )
        vol2_id = conn.insert_and_get_id(
            """
            INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
            VALUES (?, ?, ?, 'volunteer', NULL, NULL)
            """,
            ("volunteer2@envision.edu", "Ananya Iyer (Tech Volunteer)", pw_hash),
        )

        conn.execute(
            "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
            (vol1_id, game_ids["Football"]),
        )
        conn.execute(
            "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
            (vol1_id, game_ids["Quiz Competition"]),
        )
        conn.execute(
            "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
            (vol2_id, game_ids["Code Sprint"]),
        )
        conn.execute(
            "INSERT INTO volunteer_game_assignments (volunteer_id, game_id) VALUES (?, ?)",
            (vol2_id, game_ids["Robotics Arena"]),
        )

        # Students
        students = [
            ("aarav@ait.edu", "Aarav Sharma", "AIT", "ENV-AIT-1001"),
            ("diya@ait.edu", "Diya Patel", "AIT", "ENV-AIT-1002"),
            ("kabir@bec.edu", "Kabir Mehta", "BEC", "ENV-BEC-2001"),
            ("sana@bec.edu", "Sana Khan", "BEC", "ENV-BEC-2002"),
            ("vikram@cru.edu", "Vikram Rao", "CRU", "ENV-CRU-3001"),
        ]
        for email, full_name, code, qr_token in students:
            conn.insert_and_get_id(
                """
                INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
                VALUES (?, ?, ?, 'student', ?, ?)
                """,
                (email, full_name, pw_hash, college_ids[code], qr_token),
            )
