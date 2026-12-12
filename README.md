# ENVISION

**Envision** is a QR-based inter-college event management and college competition platform.

## Core Competition Concept

- The competition is strictly **college-versus-college**, not student-versus-student.
- Students participate in games using their unique QR pass.
- Valid participation points are awarded per game:
  - **Winner of a game:** `10` points
  - **Other eligible participants:** `5` points
- Every valid participation record contributes points to the student's associated college.
- **College Total Score** = Sum of all valid points earned by students belonging to that college.
- There is **no publicly visible individual student leaderboard**. All college rankings, score comparisons, and individual audit records are restricted to authorized administrators.

## Architecture

- **Backend:** FastAPI (`backend/app/`) with strict role-based authorization (`student`, `volunteer`, `admin`), Argon2 password hashing, HS256 JWT authentication, idempotent transactional score submission, and audit logging.
- **Database:** Normalized PostgreSQL schema (`database/schema.sql`) with `colleges`, `users`, `games`, `volunteer_game_assignments`, `participations` (`UNIQUE(student_id, game_id)`), and `audit_logs`. Includes a SQLite adapter for local development and automated testing.
- **Caching & Rate Limiting:** Redis (`backend/app/cache.py`) for admin college leaderboard caching, event statistics caching, and shared API rate limiting, with automatic cache invalidation on score changes.
- **Frontend:** Role-isolated dashboards (`frontend/`):
  - **Auth (`/`, `/signup`):** Sign-in and student self-registration with automatic QR pass generation.
  - **Student Portal (`/student`):** Student name, college name, scannable ISO SVG QR pass (`qrcode-generator`), and personal per-game participation history (no cumulative score, no rankings, no leaderboards).
  - **Volunteer Portal (`/volunteer`):** Assigned games, persistent high-speed QR camera scanner (native `BarcodeDetector` + downscaled `jsQR` fallback with deduplication), participant eligibility check, and participation submission.
  - **Admin Portal (`/admin`):** College competition stats, college leaderboard, winner/tie determination, individual audit records, score correction/reversal, multi-user/volunteer creation, and audit logs.

## Running Tests

```bash
python3 -m pytest -v
```

## Documentation

- [Project Summary](SUMMARY.MD)
- [API Documentation](docs/API.md)
- [Deployment Documentation](docs/DEPLOYMENT.md)
