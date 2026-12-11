# Envision Deployment Documentation

## Prerequisites

- PostgreSQL 15+
- Redis 7+
- Python 3.10+ (or Docker / Docker Compose)

## Environment Variables

Copy `.env.example` to `.env` and configure:

- `DATABASE_URL`: PostgreSQL connection string (`postgresql://user:pass@host:5432/envision`)
- `REDIS_URL`: Redis connection string (`redis://host:6379/0`)
- `JWT_SECRET`: Strong random secret key for signing JWT tokens
- `CACHE_TTL_SECONDS`: Redis cache TTL for admin college leaderboard and stats (default `60`)
- `RATE_LIMIT_REQUESTS`: Max API requests per window (default `120`)
- `RATE_LIMIT_WINDOW_SECONDS`: Rate limit window in seconds (default `60`)
- `RATE_LIMIT_STORAGE_URI`: SlowAPI counter storage. `memory://` (default) for one instance; `redis://host:6379/0` when running multiple instances

## Rate Limiting (SlowAPI)

API traffic is limited with [SlowAPI](https://github.com/laurentS/slowapi) (built on `limits`). Limits are per client IP.

| Scope | Limit |
|---|---|
| All `/api/` routes | `RATE_LIMIT_REQUESTS` per `RATE_LIMIT_WINDOW_SECONDS` (default 120/min) |
| `POST /api/v1/auth/login` | 5/min |
| `POST /api/v1/auth/register` | 5/min |
| `POST /api/v1/qr/verify` | 30/min |
| `POST /api/v1/participation` | 60/min |
| `POST /api/v1/admin/users` | 10/min |
| `PATCH /api/v1/admin/participation/{id}` | 30/min |

Exceeding a limit returns **HTTP 429**. Static assets and HTML pages are not counted against the API budget.

> Many volunteers can share one campus NAT IP. If legitimate users hit 429, raise `RATE_LIMIT_REQUESTS` or set `RATE_LIMIT_STORAGE_URI` to Redis and tune per-route limits.

## Docker Compose Deployment

```bash
docker compose up --build -d
```

PostgreSQL automatically initializes using `database/schema.sql`.

## Manual Deployment

1. Create the PostgreSQL database and apply `database/schema.sql`:
   ```bash
   psql "$DATABASE_URL" -f database/schema.sql
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Start the Envision server:
   ```bash
   uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
   ```

## Reverse Proxy, HTTPS and Client IPs

Phone camera access requires a secure context (HTTPS, or `localhost`). Terminate TLS at Caddy, Nginx or Traefik and forward traffic to Uvicorn.

Uvicorn must trust the proxy before it accepts `X-Forwarded-For`:

```bash
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 \
  --proxy-headers --forwarded-allow-ips "10.0.0.0/8"
```

- `FORWARDED_ALLOW_IPS` is read by `backend/run_server.py` and by the Dockerfile (default `127.0.0.1`).
- Set it to the proxy address or network. Use `*` only when port 8000 is **not** reachable directly from the internet.
- Without this, every request appears to come from the proxy and per-IP rate limits punish everyone.

Minimal Caddy:

```caddyfile
envision.example.com {
    reverse_proxy app:8000
}
```

**CORS:** the frontend and API are served from the same origin, so no CORS middleware is configured. If you split them (for example a CDN frontend), add `CORSMiddleware` with explicit allowed origins.

**Workers:** 2 Uvicorn workers fit a 512 MB instance; increase only after measuring memory and DB connections.

## Managed PostgreSQL on Neon

[Neon](https://neon.tech) is a serverless PostgreSQL provider with a permanent free plan. It is a good fit for a college event: the application only needs a standard PostgreSQL connection string, so **no code changes are required**.

At the time of writing, the Neon free plan includes roughly 100 CU-hours per project, 1 GB of storage per project and 5 GB of egress per project, with compute scaling to zero after about 5 minutes of inactivity. Check the current [Neon pricing page](https://neon.com/pricing) before relying on these limits.

### 1. Create the project

1. Sign in at [console.neon.tech](https://console.neon.tech) and create a project (for example `envision`).
2. Create or use the default database, for example `envision`.
3. Open **Connect** and copy the **pooled** connection string.

### 2. Use the pooled connection string

The application opens a database connection per request (`backend/app/db.py`), so prefer Neon's pooled endpoint:

```text
postgresql://USER:PASSWORD@ep-xxxx-pooler.REGION.aws.neon.tech/envision?sslmode=require
```

- The host contains `-pooler` when pooling is enabled.
- Keep `sslmode=require`; Neon requires TLS.
- Avoid pasting the direct (non-pooled) host into a high-traffic deployment unless connection pooling is added to the app.
- Adding `psycopg_pool` or PgBouncer remains the recommended next step for sustained concurrency.

### 3. Configure the environment

```bash
DATABASE_URL="postgresql://USER:PASSWORD@ep-xxxx-pooler.REGION.aws.neon.tech/envision?sslmode=require"
JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
REDIS_URL="redis://localhost:6379/0"   # optional; the app falls back to in-memory cache
```

Never commit `.env` or the connection string. `.env` is already ignored by git.

### 4. Apply the schema

```bash
psql "$DATABASE_URL" -f database/schema.sql
```

On first application start, demo data is seeded automatically if the database is empty. Seeded accounts use the password `Envision@2026`; remove or change them before a real event.

### 5. Run and verify

```bash
uvicorn backend.app.main:app --host 0.0.0.0 --port 8000
```

- http://localhost:8000/docs
- http://localhost:8000/api/v1/health
- `psql "$DATABASE_URL" -c "\dt"` should list `colleges`, `users`, `games`, `volunteer_game_assignments`, `participations` and `audit_logs`.

### Operational notes

| Topic | What to know |
|---|---|
| Cold start | Compute suspends after ~5 idle minutes; the first query afterwards is slower. Warm the database before the event. |
| Connection limits | Use the pooled endpoint; watch for "too many connections" during load tests. |
| Quotas | 100 CU-hours and 5 GB egress per project on free. A single-day event uses a small fraction. |
| Storage | 1 GB per project is far above the expected event data size. |
| Backups | Use Neon branches/restore or `pg_dump "$DATABASE_URL" > envision-$(date +%F).sql` before the event. |
| Region | Pick the region closest to the app host to reduce latency. |

### Restore a backup

```bash
psql "$DATABASE_URL" -f envision-2026-12-11.sql
```

## Pre-event deployment checklist

- [ ] `JWT_SECRET` is a strong random value (not the development default).
- [ ] Demo accounts removed or passwords changed.
- [ ] HTTPS configured (required for mobile camera scanning).
- [ ] Database warmed and a backup taken.
- [ ] Rate limits tuned for shared campus NAT IPs.
- [ ] `/api/v1/health` returns `{"status": "ok"}`.
- [ ] Load test and scan drills completed.
