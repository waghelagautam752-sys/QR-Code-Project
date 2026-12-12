# Envision API Documentation

Base URL: `/api/v1`

All protected endpoints require `Authorization: Bearer <token>`.

## Authentication

- `POST /api/v1/auth/login` — Authenticate with `email` and `password`, returns JWT `access_token` and `user` profile.
- `GET /api/v1/auth/me` — Return the authenticated user's profile.
- `GET /api/v1/auth/colleges` — Public list of participating colleges (`id`, `name`, `code`) for student registration.
- `POST /api/v1/auth/register` — Register a new student account (`full_name`, `email`, `password`, `college_id`), automatically generate a unique QR pass (`ENV-<CODE>-<HEX>`), and return a JWT.
- `GET /api/v1/health` — Health check reporting service status and whether Redis is active (`redis_active`).

## Student Endpoints (`role = student`)

Strictly scoped to the authenticated student. Never returns college totals, rankings, or other students' scores.

- `GET /api/v1/students/me` — Student name, college name, and email.
- `GET /api/v1/students/me/qr` — Student's unique QR pass token.
- `GET /api/v1/students/me/participation` — List of the student's own valid participations (`game_name`, `result` as `"Winner"` or `"Participated"`, `points_earned`).

## Volunteer Endpoints (`role = volunteer`)

Permits QR verification and participation submission only for games assigned to the volunteer.

- `GET /api/v1/volunteers/me/games` — List games assigned to the authenticated volunteer.
- `POST /api/v1/qr/verify` — Verify a student's `qr_token` for an assigned `game_id` and check eligibility.
- `POST /api/v1/participation` — Record participation (`winner` = 10 pts, `participant` = 5 pts) inside a database transaction with `idempotency_key` protection and cache invalidation.

## Admin Endpoints (`role = admin`)

Restricted exclusively to administrators.

- `GET /api/v1/admin/dashboard` — Competition summary, college leaderboard, current leader(s), and winner/tie status.
- `GET /api/v1/admin/colleges/scores` — College-wise cumulative scores.
- `GET /api/v1/admin/leaderboard/colleges` — Ranked college leaderboard with participating student and game counts.
- `GET /api/v1/admin/leaderboard/students` — Individual student participation records for auditing and verification.
- `GET /api/v1/admin/winner` — Winning college determination (or explicit tie report with `is_tie: true` and `tied_colleges`).
- `PATCH /api/v1/admin/participation/{participation_id}` — Correct or reverse a participation record (`is_valid`, `result`, `notes`) with audit logging and cache invalidation.
- `GET /api/v1/admin/audit-logs` — Recent audit trail entries.
- `GET /api/v1/admin/games` — List all games available for volunteer assignment.
- `POST /api/v1/admin/users` — Create a new `student` (with automatic QR pass) or `volunteer` (with optional `game_ids` assignments).
