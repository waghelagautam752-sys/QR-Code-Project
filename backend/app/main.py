"""FastAPI application entrypoint for Envision."""

from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from .cache import CacheService
from .config import Settings, get_settings
from .db import Database
from .otp import OTPConfig, OTPQueue
from .rate_limit import APIRateLimitMiddleware, limiter
from .routers import admin, auth, students, volunteers, whatsapp_otp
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
    otp_config = OTPConfig.from_env()
    if otp_config and (len(cfg.jwt_secret.encode()) < 32 or cfg.jwt_secret == "envision-dev-secret-change-in-production"):
        raise ValueError("Set a strong, unique JWT_SECRET before enabling WhatsApp OTP")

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
    if not db.is_postgres or pg_schema is not None:
        db.init_schema(postgres_schema_sql=pg_schema)
    if otp_config:
        if not db.is_postgres:
            db.apply_sqlite_script((ROOT_DIR / "database" / "whatsapp_otp.sql").read_text(encoding="utf-8"))
        with db.connection() as conn:
            conn.fetchone("SELECT next_at FROM whatsapp_pacer WHERE id = 1")
    if seed_on_startup:
        seed_demo_data(db)

    cache = CacheService(redis_url=cfg.redis_url, default_ttl=cfg.cache_ttl_seconds)

    app.state.settings = cfg
    app.state.db = db
    app.state.cache = cache
    app.state.otp_queue = OTPQueue(db, otp_config) if otp_config else None

    # SlowAPI: in-memory counters by default, Redis via RATE_LIMIT_STORAGE_URI.
    limiter.enabled = enable_rate_limit
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    if enable_rate_limit:
        app.add_middleware(APIRateLimitMiddleware)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
        is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        if is_https:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    app.include_router(auth.router)
    app.include_router(students.router)
    app.include_router(volunteers.router)
    app.include_router(admin.router)
    app.include_router(whatsapp_otp.router)

    @app.get("/api/v1/health")
    def health_check():
        database_active = True
        try:
            with db.connection() as conn:
                conn.fetchone("SELECT 1 AS ok")
        except Exception:
            database_active = False
        return {
            "status": "ok" if database_active else "degraded",
            "project": "Envision",
            "database_active": database_active,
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


# Preserve the local demo by default, but never auto-seed known credentials in OTP mode.
app = create_app(seed_on_startup=OTPConfig.from_env() is None)
