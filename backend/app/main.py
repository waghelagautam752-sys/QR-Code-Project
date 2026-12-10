"""FastAPI application entrypoint for Envision."""

from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .cache import CacheService
from .config import Settings, get_settings
from .db import Database
from .routers import admin, auth, students, volunteers
from .seed import seed_demo_data

ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT_DIR / "frontend"
SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"


def create_app(
    settings: Optional[Settings] = None,
    seed_on_startup: bool = False,
    enable_rate_limit: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()

    app = FastAPI(
        title="Envision API",
        description=(
            "Envision — QR-based inter-college event management and college competition platform. "
            "Students contribute points to their college's cumulative score."
        ),
        version=cfg.app_version,
    )

    db = Database(cfg.database_url)
    pg_schema = SCHEMA_PATH.read_text(encoding="utf-8") if SCHEMA_PATH.exists() else None
    db.init_schema(postgres_schema_sql=pg_schema)
    if seed_on_startup:
        seed_demo_data(db)

    cache = CacheService(redis_url=cfg.redis_url, default_ttl=cfg.cache_ttl_seconds)

    app.state.settings = cfg
    app.state.db = db
    app.state.cache = cache

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        if enable_rate_limit and request.url.path.startswith("/api/"):
            client_ip = request.client.host if request.client else "unknown"
            allowed, remaining = cache.check_rate_limit(
                identifier=client_ip,
                limit=cfg.rate_limit_requests,
                window_seconds=cfg.rate_limit_window_seconds,
            )
            if not allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"detail": "Rate limit exceeded. Please try again shortly."},
                )
            response = await call_next(request)
            response.headers["X-RateLimit-Remaining"] = str(remaining)
            return response
        return await call_next(request)

    app.include_router(auth.router)
    app.include_router(students.router)
    app.include_router(volunteers.router)
    app.include_router(admin.router)

    @app.get("/api/v1/health")
    def health_check():
        return {
            "status": "ok",
            "project": "Envision",
            "redis_active": cache.is_redis_active,
        }

    # Serve frontend pages if present
    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        @app.get("/")
        def serve_index():
            return FileResponse(str(FRONTEND_DIR / "index.html"))

        @app.get("/signup")
        def serve_signup():
            return FileResponse(str(FRONTEND_DIR / "signup.html"))

        @app.get("/student")
        def serve_student():
            return FileResponse(str(FRONTEND_DIR / "student.html"))

        @app.get("/volunteer")
        def serve_volunteer():
            return FileResponse(str(FRONTEND_DIR / "volunteer.html"))

        @app.get("/admin")
        def serve_admin():
            return FileResponse(str(FRONTEND_DIR / "admin.html"))

    return app


app = create_app(seed_on_startup=True)
