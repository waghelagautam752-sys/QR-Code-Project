"""Dynamic application configuration for Envision.

Loads environment variables and optional `.env` files safely without printing
or exposing secret values, enforces production fail-fast checks, and provides
$0.00-infrastructure defaults.
"""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any, Optional, Union

_ROOT_DIR = Path(__file__).resolve().parents[2]
_DEFAULT_ENV_PATH = _ROOT_DIR / ".env"

_VALID_ENVIRONMENTS = {"dev", "test", "prod"}
_ENV_ALIASES = {
    "dev": "dev",
    "development": "dev",
    "local": "dev",
    "test": "test",
    "testing": "test",
    "prod": "prod",
    "production": "prod",
}

_VALID_OTP_PROVIDERS = {"dev", "telegram", "smtp_pool"}

_WEAK_SECRET_VALUES = {
    "",
    "envision-dev-secret-change-in-production",
    "change-me",
    "changeme",
    "secret",
    "dev-secret",
    "test-secret",
    "default",
    "jwt-secret",
    "qr-secret",
    "password",
}

# Process-local ephemeral secrets for dev/test when no secret is configured.
# Fixed O(1) memory; kept consistent across calls within the same process.
_EPHEMERAL_DEV_JWT_SECRET: str = secrets.token_urlsafe(48)
_EPHEMERAL_DEV_QR_SECRET: str = secrets.token_urlsafe(48)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parse_bool(raw: Union[bool, str, int, None], default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return bool(raw)
    clean = str(raw).strip().lower()
    if clean in {"1", "true", "yes", "on"}:
        return True
    if clean in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid boolean configuration value: {clean!r}")


def _parse_int(raw: Union[int, str, None], default: int, name: str) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Configuration {name} must be an integer") from exc


def _parse_string_tuple(raw: Union[str, list[str], tuple[str, ...], None]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, tuple):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    if isinstance(raw, list):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    clean = str(raw).strip()
    if not clean:
        return ()
    if clean.startswith("["):
        try:
            parsed = json.loads(clean)
            if isinstance(parsed, list):
                return tuple(str(item).strip() for item in parsed if str(item).strip())
        except json.JSONDecodeError as exc:
            raise ValueError("List configuration value contains invalid JSON") from exc
    return tuple(part.strip() for part in clean.split(",") if part.strip())


def _unescape_double_quoted(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


def load_dotenv_safe(env_path: Optional[Path] = None) -> dict[str, str]:
    """Parse a `.env` file into a dict without mutating `os.environ` or logging secrets."""
    target = env_path if env_path is not None else _DEFAULT_ENV_PATH
    if not target.is_file():
        return {}

    parsed: dict[str, str] = {}
    content = target.read_text(encoding="utf-8")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = _unescape_double_quoted(val[1:-1])
        elif len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            val = val[1:-1]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        parsed[key] = val
    return parsed


def _is_weak_secret(secret: str) -> bool:
    clean = secret.strip()
    return clean.lower() in _WEAK_SECRET_VALUES or len(clean) < 32


def _is_vercel_env() -> bool:
    return _parse_bool(os.getenv("VERCEL"), default=False) or bool(
        os.getenv("VERCEL_ENV", "").strip()
    )


def _is_render_env() -> bool:
    return _parse_bool(os.getenv("RENDER"), default=False) or bool(
        os.getenv("RENDER_SERVICE_ID", "").strip()
    )

def is_serverless_runtime(settings: Optional["Settings"] = None) -> bool:
    """Return True when running inside a serverless runtime (e.g., Vercel)."""
    if settings is not None and bool(getattr(settings, "is_vercel", False)):
        return True
    return _is_vercel_env()


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings for Envision."""

    environment: str = "dev"
    app_name: str = "Envision"
    app_version: str = "1.0.0"

    # Primary ACID DB ($0.00 Neon.tech PostgreSQL or SQLite WAL) & optional Redis
    database_url: str = "sqlite:///./envision.db"
    db_pool_min_size: int = 1
    db_pool_max_size: int = 5
    db_statement_timeout_ms: int = 5000
    redis_url: str = ""
    cache_ttl_seconds: int = 60

    # JWT & Session Lifetimes
    jwt_secret: str = field(default="", repr=False)
    jwt_algorithm: str = "HS256"
    jwt_access_exp_minutes: int = 15
    refresh_exp_hours: int = 12
    refresh_reuse_grace_seconds: int = 10

    # Rotating HMAC QR Pass Settings
    qr_hmac_secret: str = field(default="", repr=False)
    qr_rotation_seconds: int = 30
    qr_window_buckets: int = 3
    allow_static_qr_fallback: bool = False

    # Turnstile & Proof-of-Work Challenge
    turnstile_secret_key: str = field(default="", repr=False)
    turnstile_site_key: str = ""
    pow_difficulty: int = 14
    disable_challenge_for_tests: bool = False

    # Pluggable $0.00 OTP & Admin TOTP
    otp_provider: str = "dev"
    telegram_bot_token: str = field(default="", repr=False)
    smtp_pool_json: str = field(default="[]", repr=False)
    admin_totp_issuer: str = "EnvisionQR"

    # Optional Root Admin Bootstrap Password (never printed/logged)
    admin_password: str = field(default="", repr=False)
    password_pepper: str = field(default="", repr=False)

    # HTTP Security, Proxy & Rate Limiting
    cors_origins: tuple[str, ...] = ()
    trusted_proxies: tuple[str, ...] = ()
    cookie_secure: Optional[bool] = None
    max_json_body_bytes: int = 16384
    rate_limit_requests: int = 1000
    rate_limit_window_seconds: int = 60
    require_otp_on_register: Optional[bool] = None
    live_sse_max_per_user: Optional[int] = None

    def __post_init__(self) -> None:
        norm_env = _ENV_ALIASES.get(str(self.environment).strip().lower())
        if norm_env not in _VALID_ENVIRONMENTS:
            raise ValueError(
                f"Invalid environment {self.environment!r}; expected one of dev, test, prod"
            )
        object.__setattr__(self, "environment", norm_env)

        if self.cookie_secure is not None:
            object.__setattr__(self, "cookie_secure", _parse_bool(self.cookie_secure, default=False))
        object.__setattr__(
            self,
            "allow_static_qr_fallback",
            _parse_bool(self.allow_static_qr_fallback, default=False),
        )

        # Normalize tuple fields if callers pass str or list
        object.__setattr__(self, "cors_origins", _parse_string_tuple(self.cors_origins))
        object.__setattr__(self, "trusted_proxies", _parse_string_tuple(self.trusted_proxies))

        if norm_env == "prod" and "*" in self.trusted_proxies:
            raise ValueError("TRUSTED_PROXIES cannot contain '*' in prod")

        if self.require_otp_on_register is None:
            object.__setattr__(self, "require_otp_on_register", False)
        else:
            object.__setattr__(
                self, "require_otp_on_register", _parse_bool(self.require_otp_on_register, default=False)
            )

        if self.live_sse_max_per_user is None:
            if norm_env != "test":
                object.__setattr__(self, "live_sse_max_per_user", 5)
        else:
            parsed_sse_cap = int(self.live_sse_max_per_user)
            if parsed_sse_cap < 1:
                raise ValueError("live_sse_max_per_user must be >= 1")
            object.__setattr__(self, "live_sse_max_per_user", parsed_sse_cap)

        # Validate integer bounds
        if self.jwt_access_exp_minutes < 1:
            raise ValueError("jwt_access_exp_minutes must be >= 1")
        if self.refresh_exp_hours < 1:
            raise ValueError("refresh_exp_hours must be >= 1")
        if self.refresh_reuse_grace_seconds < 0:
            raise ValueError("refresh_reuse_grace_seconds must be >= 0")
        if self.qr_rotation_seconds < 5:
            raise ValueError("qr_rotation_seconds must be >= 5")
        if self.qr_window_buckets < 1:
            raise ValueError("qr_window_buckets must be >= 1")
        if not (0 <= self.pow_difficulty <= 32):
            raise ValueError("pow_difficulty must be between 0 and 32")
        if self.max_json_body_bytes < 1024:
            raise ValueError("max_json_body_bytes must be >= 1024")
        if self.db_pool_min_size < 1 or self.db_pool_max_size < self.db_pool_min_size:
            raise ValueError("Invalid database pool bounds")
        if self.db_statement_timeout_ms < 100:
            raise ValueError("db_statement_timeout_ms must be >= 100")

        # Validate secrets (fail fast in prod or Vercel serverless; ephemeral only in local dev/test)
        require_strong_secrets = norm_env == "prod" or _is_vercel_env()
        jwt_secret_clean = (self.jwt_secret or "").strip()
        if require_strong_secrets:
            if _is_weak_secret(jwt_secret_clean):
                raise ValueError(
                    "JWT_SECRET must be set to a strong non-default secret (>= 32 chars) in prod/Vercel"
                )
        elif not jwt_secret_clean or jwt_secret_clean == "envision-dev-secret-change-in-production":
            object.__setattr__(self, "jwt_secret", _EPHEMERAL_DEV_JWT_SECRET)

        qr_secret_clean = (self.qr_hmac_secret or "").strip()
        if require_strong_secrets:
            if _is_weak_secret(qr_secret_clean):
                raise ValueError(
                    "QR_HMAC_SECRET must be set to a strong non-default secret (>= 32 chars) in prod/Vercel"
                )
        elif not qr_secret_clean or qr_secret_clean == "envision-dev-secret-change-in-production":
            object.__setattr__(self, "qr_hmac_secret", _EPHEMERAL_DEV_QR_SECRET)

        pepper_clean = (self.password_pepper or "").strip()
        if pepper_clean and _is_weak_secret(pepper_clean):
            raise ValueError(
                "PASSWORD_PEPPER must be a strong non-default secret (>= 32 chars) when set"
            )
        object.__setattr__(self, "password_pepper", pepper_clean)

        # Normalize Neon PostgreSQL sslmode if missing on neon.tech URLs
        db_url = (self.database_url or "").strip()
        if (
            (db_url.startswith("postgresql://") or db_url.startswith("postgres://"))
            and ("neon.tech" in db_url or norm_env == "prod")
            and "sslmode=" not in db_url
        ):
            sep = "&" if "?" in db_url else "?"
            object.__setattr__(self, "database_url", f"{db_url}{sep}sslmode=require")

        # Challenge bypass strictly forbidden in prod
        disable_challenge = _parse_bool(self.disable_challenge_for_tests, default=False)
        if norm_env == "prod" and disable_challenge:
            raise ValueError("disable_challenge_for_tests cannot be enabled in prod")
        object.__setattr__(self, "disable_challenge_for_tests", disable_challenge)

        # Validate OTP provider & SMTP pool JSON
        otp_prov = (self.otp_provider or "dev").strip().lower()
        if otp_prov not in _VALID_OTP_PROVIDERS:
            raise ValueError(
                f"Invalid otp_provider {self.otp_provider!r}; expected dev, telegram, or smtp_pool"
            )
        object.__setattr__(self, "otp_provider", otp_prov)

        smtp_raw = (self.smtp_pool_json or "[]").strip() or "[]"
        try:
            smtp_parsed = json.loads(smtp_raw)
        except json.JSONDecodeError as exc:
            raise ValueError("SMTP_POOL_JSON must be a valid JSON array") from exc
        if not isinstance(smtp_parsed, list) or not all(isinstance(item, dict) for item in smtp_parsed):
            raise ValueError("SMTP_POOL_JSON must be a JSON array of objects")
        object.__setattr__(self, "smtp_pool_json", smtp_raw)

        if norm_env == "prod":
            if otp_prov == "telegram" and not (self.telegram_bot_token or "").strip():
                raise ValueError("TELEGRAM_BOT_TOKEN is required when otp_provider='telegram' in prod")
            if otp_prov == "smtp_pool" and not smtp_parsed:
                raise ValueError("SMTP_POOL_JSON must not be empty when otp_provider='smtp_pool' in prod")

    @property
    def jwt_exp_minutes(self) -> int:
        """Backward-compatible alias for `jwt_access_exp_minutes`."""
        return self.jwt_access_exp_minutes

    @property
    def qr_token_ttl_seconds(self) -> int:
        """Alias for `qr_rotation_seconds` (rotating `env2` HMAC QR pass TTL)."""
        return self.qr_rotation_seconds

    @property
    def parsed_smtp_pool(self) -> list[dict[str, Any]]:
        """Return parsed SMTP pool configuration entries."""
        return json.loads(self.smtp_pool_json or "[]")

    @property
    def is_prod(self) -> bool:
        return self.environment == "prod"

    @property
    def is_test(self) -> bool:
        return self.environment == "test"

    @property
    def is_dev(self) -> bool:
        return self.environment == "dev"

    @property
    def is_vercel(self) -> bool:
        return _is_vercel_env()

    @property
    def is_render(self) -> bool:
        return _is_render_env()

    @property
    def redacted_database_url(self) -> str:
        """Return database URL with any embedded password masked for safe logging."""
        return re.sub(r"://([^:/?#]+):([^@]+)@", r"://\1:***@", self.database_url)


_UNSET = object()


def get_settings(env_file: Any = _UNSET) -> Settings:
    """Dynamically construct `Settings` from environment variables and `.env`.

    Explicit process environment variables always take precedence over `.env`.
    During pytest runs (when `PYTEST_CURRENT_TEST` is set), the workspace `.env`
    is skipped unless `env_file` is explicitly provided, keeping tests isolated.
    """
    if env_file is _UNSET:
        file_env = {} if os.getenv("PYTEST_CURRENT_TEST") else load_dotenv_safe(_DEFAULT_ENV_PATH)
    elif env_file is None:
        file_env = {}
    else:
        file_env = load_dotenv_safe(Path(env_file))

    def _get(key: str, default: str = "") -> str:
        if key in os.environ:
            return os.environ[key]
        return file_env.get(key, default)

    raw_env = (
        _get("ENVIRONMENT")
        or _get("APP_ENV")
        or _get("ENV")
        or "dev"
    )
    norm_env = _ENV_ALIASES.get(raw_env.strip().lower(), raw_env.strip().lower())

    raw_disable_challenge = _get("DISABLE_CHALLENGE_FOR_TESTS", "")
    disable_challenge = (
        _parse_bool(raw_disable_challenge)
        if raw_disable_challenge.strip() != ""
        else (norm_env == "test")
    )

    jwt_exp_raw = _get("JWT_ACCESS_EXP_MINUTES") or _get("JWT_EXP_MINUTES")

    raw_req_otp = _get("REQUIRE_OTP_ON_REGISTER", "")
    require_otp_on_register = (
        _parse_bool(raw_req_otp)
        if raw_req_otp.strip() != ""
        else False
    )

    raw_sse_cap = _get("LIVE_SSE_MAX_PER_USER", "").strip()
    if raw_sse_cap:
        live_sse_max_per_user: Optional[int] = _parse_int(raw_sse_cap, 5, "LIVE_SSE_MAX_PER_USER")
    else:
        live_sse_max_per_user = None if norm_env == "test" else 5

    raw_cookie_secure = _get("COOKIE_SECURE", "").strip()
    cookie_secure: Optional[bool] = (
        _parse_bool(raw_cookie_secure) if raw_cookie_secure != "" else None
    )

    return Settings(
        environment=raw_env,
        app_name=_get("APP_NAME", "Envision") or "Envision",
        app_version=_get("APP_VERSION", "1.0.0") or "1.0.0",
        database_url=_get("DATABASE_URL", "sqlite:///./envision.db") or "sqlite:///./envision.db",
        db_pool_min_size=_parse_int(_get("DB_POOL_MIN_SIZE"), 1, "DB_POOL_MIN_SIZE"),
        db_pool_max_size=_parse_int(_get("DB_POOL_MAX_SIZE"), 5, "DB_POOL_MAX_SIZE"),
        db_statement_timeout_ms=_parse_int(
            _get("DB_STATEMENT_TIMEOUT_MS"), 5000, "DB_STATEMENT_TIMEOUT_MS"
        ),
        redis_url=(
            _get("REDIS_URL").strip()
            or _get("KV_URL").strip()
            or _get("UPSTASH_REDIS_URL").strip()
            or ""
        ),
        cache_ttl_seconds=_parse_int(_get("CACHE_TTL_SECONDS"), 60, "CACHE_TTL_SECONDS"),
        jwt_secret=_get("JWT_SECRET", ""),
        jwt_access_exp_minutes=_parse_int(jwt_exp_raw, 15, "JWT_ACCESS_EXP_MINUTES"),
        refresh_exp_hours=_parse_int(_get("REFRESH_EXP_HOURS"), 12, "REFRESH_EXP_HOURS"),
        refresh_reuse_grace_seconds=_parse_int(
            _get("REFRESH_REUSE_GRACE_SECONDS"), 10, "REFRESH_REUSE_GRACE_SECONDS"
        ),
        qr_hmac_secret=_get("QR_HMAC_SECRET", ""),
        qr_rotation_seconds=_parse_int(
            _get("QR_ROTATION_SECONDS") or _get("QR_TOKEN_TTL_SECONDS"),
            30,
            "QR_ROTATION_SECONDS",
        ),
        qr_window_buckets=_parse_int(_get("QR_WINDOW_BUCKETS"), 3, "QR_WINDOW_BUCKETS"),
        allow_static_qr_fallback=_parse_bool(_get("ALLOW_STATIC_QR_FALLBACK"), default=False),
        turnstile_secret_key=_get("TURNSTILE_SECRET_KEY", ""),
        turnstile_site_key=_get("TURNSTILE_SITE_KEY", ""),
        pow_difficulty=_parse_int(_get("POW_DIFFICULTY"), 14, "POW_DIFFICULTY"),
        disable_challenge_for_tests=disable_challenge,
        otp_provider=_get("OTP_PROVIDER", "dev") or "dev",
        telegram_bot_token=_get("TELEGRAM_BOT_TOKEN", ""),
        smtp_pool_json=_get("SMTP_POOL_JSON", "[]") or "[]",
        admin_totp_issuer=_get("ADMIN_TOTP_ISSUER", "EnvisionQR") or "EnvisionQR",
        admin_password=_get("ENVISION_ADMIN_PASSWORD", ""),
        password_pepper=_get("PASSWORD_PEPPER", ""),
        cors_origins=_parse_string_tuple(_get("CORS_ORIGINS", "")),
        trusted_proxies=_parse_string_tuple(_get("TRUSTED_PROXIES", "")),
        cookie_secure=cookie_secure,
        max_json_body_bytes=_parse_int(_get("MAX_JSON_BODY_BYTES"), 16384, "MAX_JSON_BODY_BYTES"),
        rate_limit_requests=_parse_int(_get("RATE_LIMIT_REQUESTS"), 1000, "RATE_LIMIT_REQUESTS"),
        require_otp_on_register=require_otp_on_register,
        live_sse_max_per_user=live_sse_max_per_user,
        rate_limit_window_seconds=_parse_int(
            _get("RATE_LIMIT_WINDOW_SECONDS"), 60, "RATE_LIMIT_WINDOW_SECONDS"
        ),
    )
