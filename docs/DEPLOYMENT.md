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
3. Start the Envision server (multi-worker with Redis):
   ```bash
   export PGPASSWORD='your_postgres_password'
   export DATABASE_URL="postgresql://postgres@localhost:5432/envision"
   export REDIS_URL="redis://localhost:6379/0"
   python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8001 --workers 4
   ```
