"""FastAPI application entrypoint and pure-ASGI Edge Shield wiring for Envision."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .cache import CacheService
from .config import Settings, get_settings, is_serverless_runtime
from .db import Database
from .engine.fast_json import HAS_ORJSON, FastJSONResponse
from .engine.http_engine import HttpPerformanceEngineMiddleware
from .engine.metrics import ENGINE_METRICS
from .engine.session_store import SESSION_STORE
from .middleware import ChallengeService, EdgeShieldMiddleware, install_error_handlers
from .otp import OTPService
from .rate_limit import APIRateLimitMiddleware, BoundedTokenBucketShield, limiter
from .routers import admin, auth, live, reset, students, volunteers
from .security import authenticate_bearer_token, get_audit_mode_state
from .seed import seed_defaults, seed_demo_data
from .services.live_graph import LiveGraphAggregator

logger = logging.getLogger("envision.app")

ROOT_DIR = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT_DIR / "frontend"
SCHEMA_PATH = ROOT_DIR / "database" / "schema.sql"

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="6" fill="#070404"/>'
    '<path d="M8 8h16v4H12v3h10v3H12v2h12v4H8z" fill="#FF3D00"/>'
    "</svg>"
)

_HTML_PAGE_ROUTES: dict[str, tuple[str, ...]] = {
    "/": ("index.html",),
    "/home": ("home.html", "index.html"),
    "/signup": ("signup.html",),
    "/student": ("student.html",),
    "/volunteer": ("volunteer.html",),
    "/admin": ("admin.html",),
    "/reset": ("reset.html", "admin.html"),
}


def _resolve_safe_frontend_file(candidates: tuple[str, ...]) -> Path:
    base_dir = FRONTEND_DIR.resolve()
    for filename in candidates:
        candidate = (base_dir / filename).resolve()
        if base_dir in candidate.parents and candidate.is_file():
            return candidate
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "NOT_FOUND", "message": "Requested frontend page was not found"},
    )


def create_app(
    settings: Optional[Settings] = None,
    seed_on_startup: Optional[bool] = None,
    enable_rate_limit: bool = True,
) -> FastAPI:
    """Create the FastAPI application with lifespan DB/cache/live-graph wiring and EdgeShield."""
    cfg = settings or get_settings()
    should_seed = (not cfg.is_prod) if seed_on_startup is None else bool(seed_on_startup)

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        db = Database(cfg.database_url)
        cache: Optional[CacheService] = None
        live_graph: Optional[LiveGraphAggregator] = None
        try:
            run_migrations_env = os.getenv("RUN_MIGRATIONS_ON_STARTUP", "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            if db.is_postgres and is_serverless_runtime(cfg) and not run_migrations_env:
                logger.info(
                    json.dumps(
                        {
                            "event": "schema_init_skipped_serverless",
                            "storage": "postgres",
                        }
                    )
                )
            else:
                schema_path = SCHEMA_PATH
                if not schema_path.exists():
                    cwd_schema = Path.cwd() / "database" / "schema.sql"
                    if cwd_schema.exists():
                        schema_path = cwd_schema
                if db.is_postgres and not schema_path.exists():
                    logger.warning(
                        json.dumps(
                            {
                                "event": "schema_sql_missing",
                                "expected_path": str(SCHEMA_PATH),
                            }
                        )
                    )
                pg_schema = schema_path.read_text(encoding="utf-8") if schema_path.exists() else None
                if not db.is_postgres or pg_schema is not None:
                    db.init_schema(postgres_schema_sql=pg_schema)

            if should_seed:
                if cfg.is_prod:
                    seed_defaults(db, settings=cfg, seed_demo_users=False)
                else:
                    seed_demo_data(db, settings=cfg, seed_demo_users=True)

            cache = CacheService(redis_url=cfg.redis_url, default_ttl=cfg.cache_ttl_seconds)
            SESSION_STORE.bind_cache(cache)
            shield.bind_cache(cache)
            live_graph = LiveGraphAggregator(
                db=db,
                cache=cache,
                max_subscribers_per_user=cfg.live_sse_max_per_user,
            )
            otp_service = OTPService(db=db, settings=cfg)

            fastapi_app.state.db = db
            if getattr(fastapi_app.state, "challenge_service", None) is not None:
                fastapi_app.state.challenge_service.db = db
            fastapi_app.state.cache = cache
            fastapi_app.state.live_graph = live_graph
            fastapi_app.state.otp_service = otp_service

            logger.info(
                json.dumps(
                    {
                        "event": "app_startup_complete",
                        "environment": cfg.environment,
                        "storage": "postgres" if db.is_postgres else "sqlite-wal",
                        "cache": "redis" if cache.is_redis_active else "memory",
                        "seeded": should_seed,
                    }
                )
            )
            yield
        finally:
            challenge_svc = getattr(fastapi_app.state, "challenge_service", None)
            if challenge_svc is not None and hasattr(challenge_svc, "close"):
                challenge_svc.close()
            if live_graph is not None:
                live_graph.close()
            shield.bind_cache(None)
            SESSION_STORE.clear_cache()
            if cache is not None:
                cache.close()
            db.close()
            logger.info(json.dumps({"event": "app_shutdown_complete"}))

    app = FastAPI(
        title="Envision API",
        description=(
            "Envision — QR-based inter-college event management and college competition platform. "
            "Students contribute points to their college's cumulative score."
        ),
        version=cfg.app_version,
        lifespan=lifespan,
        default_response_class=FastJSONResponse,
    )

    shield = BoundedTokenBucketShield.from_settings(cfg, enabled=enable_rate_limit)
    limiter.enabled = enable_rate_limit

    app.state.settings = cfg
    app.state.limiter = limiter
    app.state.shield = shield
    app.state.challenge_service = ChallengeService(settings=cfg)
    app.state.db = None
    app.state.cache = None
    app.state.live_graph = None

    install_error_handlers(app)

    # Middleware stack (added inner-to-outer so EdgeShieldMiddleware is outermost):
    cors_origins = list(cfg.cors_origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=bool(cors_origins and "*" not in cors_origins),
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-Id"],
        expose_headers=["X-Request-Id", "X-Backup-SHA256", "Content-Disposition"],
    )
    if enable_rate_limit:
        app.add_middleware(APIRateLimitMiddleware)
    app.add_middleware(HttpPerformanceEngineMiddleware)
    app.add_middleware(EdgeShieldMiddleware, settings=cfg, shield=shield)

    # Mount all API routers
    app.include_router(auth.router)
    app.include_router(students.router)
    app.include_router(volunteers.router)
    app.include_router(admin.router)
    app.include_router(live.router)
    app.include_router(reset.router)

    health_cache: dict[str, Any] = {"ts": 0.0, "database_active": False, "audit_mode": {"enabled": False, "read_only_freeze": False}}
    health_cache_ttl_s = 10.0

    @app.get("/api/health", tags=["Health"])
    @app.get("/api/v1/health", tags=["Health"])
    def health_check(request: Request, deep: int = 0) -> dict[str, Any]:
        db: Optional[Database] = getattr(request.app.state, "db", None)
        cache: Optional[CacheService] = getattr(request.app.state, "cache", None)
        database_active = False
        storage = "uninitialized"
        audit_mode = {"enabled": False, "read_only_freeze": False}
        use_serverless_microcache = is_serverless_runtime(cfg) and not bool(deep)

        if db is not None:
            storage = "postgres" if db.is_postgres else "sqlite-wal"
            now_mono = time.monotonic()
            if (
                use_serverless_microcache
                and health_cache["database_active"]
                and (now_mono - health_cache["ts"]) < health_cache_ttl_s
            ):
                database_active = True
                audit_mode = dict(health_cache["audit_mode"])
            else:
                try:
                    cached_audit = (
                        SESSION_STORE.get_audit_mode()
                        if (cache is not None and cache.is_redis_active and SESSION_STORE.is_active and not bool(deep))
                        else None
                    )
                    if cached_audit is not None:
                        audit_mode = cached_audit
                        if not use_serverless_microcache or not health_cache["database_active"]:
                            database_active = db.ping()
                        else:
                            database_active = True
                    else:
                        audit_mode = get_audit_mode_state(db)
                        database_active = True
                    if database_active:
                        health_cache["ts"] = now_mono
                        health_cache["database_active"] = True
                        health_cache["audit_mode"] = dict(audit_mode)
                except Exception:
                    database_active = False
                    health_cache["database_active"] = False

        redis_active = bool(cache is not None and cache.is_redis_active)
        is_admin = False
        auth_header = request.headers.get("authorization", "")
        if db is not None and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            if token:
                try:
                    authed = authenticate_bearer_token(token, db, cfg)
                    is_admin = authed.role == "admin"
                except Exception:
                    is_admin = False

        metrics_snap = ENGINE_METRICS.snapshot()
        if is_admin:
            metrics_payload: dict[str, Any] = metrics_snap
        else:
            metrics_payload = {
                "rps_60s": metrics_snap["rps_60s"],
                "error_rate_60s_pct": metrics_snap["error_rate_60s_pct"],
                "slow_requests_count": metrics_snap["slow_requests_count"],
                "route_count": len(metrics_snap["routes"]),
                "routes": {},
            }

        return {
            "status": "ok" if database_active else "degraded",
            "database": "ok" if database_active else "error",
            "storage": storage,
            "cache": "redis" if redis_active else "memory",
            "audit_mode": audit_mode,
            "project": cfg.app_name,
            "database_active": database_active,
            "redis_active": redis_active,
            "serverless_polling": is_serverless_runtime(cfg),
            "engine": {
                "json_backend": "orjson" if HAS_ORJSON else "stdlib",
                "metrics": metrics_payload,
            },
        }

    @app.get("/api/warm", tags=["Health"])
    @app.get("/api/v1/warm", tags=["Health"])
    def warm_runtime(request: Request) -> dict[str, Any]:
        """Lightweight keep-warm hook pre-heating DB pool, Redis socket, and L1 catalog caches."""
        db: Optional[Database] = getattr(request.app.state, "db", None)
        cache: Optional[CacheService] = getattr(request.app.state, "cache", None)
        warmed: list[str] = []
        now_mono = time.monotonic()

        if db is not None:
            if not health_cache["database_active"] or (now_mono - health_cache["ts"]) >= 20.0:
                try:
                    audit_mode = get_audit_mode_state(db)
                    health_cache["ts"] = now_mono
                    health_cache["database_active"] = True
                    health_cache["audit_mode"] = dict(audit_mode)
                    warmed.append("db_pool")
                except Exception:
                    health_cache["database_active"] = False
            else:
                warmed.append("db_pool_cached")

        if cache is not None and cache.redis_url:
            try:
                if cache.get_str("envision:sys:audit_mode", l1_ttl_seconds=10.0) is not None:
                    warmed.append("redis_audit")
                elif cache.is_redis_active:
                    warmed.append("redis_connected")
            except Exception:
                pass

        # Pre-warm public colleges L1 micro-cache without exposing private user data.
        if cache is not None and db is not None:
            try:
                if cache.get_str("envision:public:colleges", l1_ttl_seconds=15.0) is not None:
                    warmed.append("l1_colleges")
            except Exception:
                pass

        return {
            "ok": True,
            "warmed": warmed,
            "redis_active": bool(cache is not None and cache.is_redis_active),
            "database_active": bool(health_cache["database_active"]),
        }

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(
            content=_FAVICON_SVG,
            media_type="image/svg+xml",
            headers={
                "Cache-Control": "public, max-age=86400, s-maxage=604800",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> Response:
        public_sw = ROOT_DIR / "public" / "sw.js"
        sw_path = public_sw if public_sw.is_file() else (FRONTEND_DIR / "sw.js")
        if not sw_path.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "Service worker not found"},
            )
        return Response(
            content=sw_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
            },
        )

    # Serve frontend static assets & HTML routes safely
    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        def _register_html_route(route_path: str, candidates: tuple[str, ...]) -> None:
            def _serve_page() -> FileResponse:
                return FileResponse(str(_resolve_safe_frontend_file(candidates)))

            app.add_api_route(
                route_path,
                _serve_page,
                methods=["GET"],
                include_in_schema=False,
            )

        for route_path, file_candidates in _HTML_PAGE_ROUTES.items():
            _register_html_route(route_path, file_candidates)

    return app


app = create_app()
