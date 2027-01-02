"""Pluggable $0.00 OTP verification providers and ACID OTPService for Envision."""

from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import hmac
import json
import logging
import secrets
import smtplib
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence
import urllib.error
import urllib.request

from .cache import BoundedTTLCache
from .config import Settings, get_settings
from .db import DBConnection, Database, DuplicateRecordError

logger = logging.getLogger("envision.otp")

VALID_OTP_CHANNELS = frozenset({"telegram", "email", "dev"})
VALID_OTP_PURPOSES = frozenset({"register", "login", "reset"})


class OTPError(Exception):
    """Base structured OTP error."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)


class OTPProviderNotConfiguredError(OTPError):
    """Raised when a requested OTP transport is disabled or unconfigured."""

    def __init__(self, message: str = "OTP delivery channel is not configured") -> None:
        super().__init__("OTP_PROVIDER_NOT_CONFIGURED", message, status_code=503)


class OTPDeliveryError(OTPError):
    """Raised when all available providers fail to deliver an OTP."""

    def __init__(self, message: str = "Failed to deliver verification code") -> None:
        super().__init__("OTP_DELIVERY_FAILED", message, status_code=503)


class OTPVerificationError(OTPError):
    """Raised when OTP verification or verification-token consumption fails."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    if not isinstance(data, str) or not data:
        raise ValueError("Empty base64url segment")
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _mask_target(target: str) -> str:
    clean = str(target or "").strip()
    if "@" in clean:
        local, domain = clean.split("@", 1)
        head = local[:2] if len(local) >= 2 else local[:1]
        return f"{head}***@{domain}"
    if len(clean) <= 4:
        return "***"
    return f"{clean[:2]}***{clean[-2:]}"


def _log_otp_event(level: int, event: str, request_id: str = "", **fields: Any) -> None:
    payload = {"event": event, "request_id": request_id, **fields}
    logger.log(level, json.dumps(payload, default=str))


class VerificationProvider(ABC):
    """Abstract interface for $0.00 OTP verification transports."""

    channel: str

    @abstractmethod
    def send_otp(
        self,
        target: str,
        code: str,
        *,
        purpose: str,
        expires_in_s: int = 300,
        request_id: str = "",
    ) -> bool:
        """Deliver a 6-digit OTP code to `target`. Raises OTPError on failure."""


class TelegramOTPProvider(VerificationProvider):
    """Free Telegram Bot API OTP transport using stdlib `urllib.request`."""

    channel = "telegram"

    def __init__(
        self,
        bot_token: str,
        *,
        api_base_url: str = "https://api.telegram.org",
        timeout_seconds: float = 5.0,
        urlopen_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.api_base_url = (api_base_url or "https://api.telegram.org").rstrip("/")
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self._urlopen = urlopen_fn or urllib.request.urlopen

    def send_otp(
        self,
        target: str,
        code: str,
        *,
        purpose: str,
        expires_in_s: int = 300,
        request_id: str = "",
    ) -> bool:
        if not self.bot_token:
            raise OTPProviderNotConfiguredError("Telegram bot token is not configured")

        chat_id = str(target or "").strip()
        if not chat_id:
            raise OTPDeliveryError("Telegram target chat_id is required")

        ttl_mins = max(1, int(expires_in_s) // 60)
        body = json.dumps(
            {
                "chat_id": chat_id,
                "text": (
                    f"Envision verification code ({purpose}): {code}\n"
                    f"Valid for {ttl_mins} minute(s). Do not share this code."
                ),
            }
        ).encode("utf-8")

        url = f"{self.api_base_url}/bot{self.bot_token}/sendMessage"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(parsed, dict) or not bool(parsed.get("ok")):
                    raise OTPDeliveryError("Telegram Bot API rejected message delivery")
        except OTPError:
            _log_otp_event(
                logging.WARNING,
                "otp_telegram_failed",
                request_id=request_id,
                target=_mask_target(chat_id),
                purpose=purpose,
                reason="api_rejected",
            )
            raise
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            _log_otp_event(
                logging.WARNING,
                "otp_telegram_failed",
                request_id=request_id,
                target=_mask_target(chat_id),
                purpose=purpose,
                error_type=type(exc).__name__,
            )
            raise OTPDeliveryError("Failed to deliver OTP via Telegram") from exc

        _log_otp_event(
            logging.INFO,
            "otp_telegram_sent",
            request_id=request_id,
            target=_mask_target(chat_id),
            purpose=purpose,
        )
        return True


@dataclass(frozen=True)
class SMTPProviderConfig:
    """Configuration for a single SMTP relay inside `MultiSMTPPoolProvider`."""

    host: str
    port: int = 587
    username: str = ""
    password: str = ""
    from_email: str = ""
    use_tls: bool = True
    use_ssl: bool = False
    daily_quota: int = 100
    name: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], index: int) -> "SMTPProviderConfig":
        host = str(raw.get("host") or "").strip()
        if not host:
            raise ValueError(f"SMTP provider at index {index} is missing 'host'")
        port = int(raw.get("port", 465 if raw.get("use_ssl") else 587))
        username = str(raw.get("username") or "").strip()
        password = str(raw.get("password") or "")
        from_email = str(raw.get("from_email") or username or "noreply@envision.local").strip()
        use_ssl = bool(raw.get("use_ssl", False))
        use_tls = bool(raw.get("use_tls", not use_ssl))
        daily_quota = max(1, int(raw.get("daily_quota", 100)))
        name = str(raw.get("name") or f"smtp-{index}:{host}:{port}").strip()
        return cls(
            host=host,
            port=port,
            username=username,
            password=password,
            from_email=from_email,
            use_tls=use_tls,
            use_ssl=use_ssl,
            daily_quota=daily_quota,
            name=name,
        )


@dataclass
class _SMTPProviderState:
    date_key: str
    sent_today: int = 0
    consecutive_failures: int = 0
    circuit_open_until: float = 0.0


class MultiSMTPPoolProvider(VerificationProvider):
    """Round-robin free SMTP pool with per-provider daily quota and circuit breaker."""

    channel = "email"

    def __init__(
        self,
        providers: Sequence[Mapping[str, Any]],
        *,
        failure_threshold: int = 2,
        backoff_base_seconds: float = 30.0,
        backoff_max_seconds: float = 300.0,
        timeout_seconds: float = 5.0,
        smtp_factory: Optional[Callable[[SMTPProviderConfig, float], Any]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        date_fn: Optional[Callable[[], str]] = None,
    ) -> None:
        self._configs = [SMTPProviderConfig.from_mapping(item, idx) for idx, item in enumerate(providers)]
        self.failure_threshold = max(1, int(failure_threshold))
        self.backoff_base_seconds = max(1.0, float(backoff_base_seconds))
        self.backoff_max_seconds = max(self.backoff_base_seconds, float(backoff_max_seconds))
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self._smtp_factory = smtp_factory
        self._clock = clock_fn or time.monotonic
        self._date_fn = date_fn or (lambda: _utc_now().strftime("%Y-%m-%d"))

        self._lock = threading.RLock()
        self._rr_index = 0
        today = self._date_fn()
        self._states = [_SMTPProviderState(date_key=today) for _ in self._configs]

    def _open_smtp_client(self, cfg: SMTPProviderConfig) -> Any:
        if self._smtp_factory is not None:
            return self._smtp_factory(cfg, self.timeout_seconds)
        if cfg.use_ssl:
            return smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=self.timeout_seconds)
        client = smtplib.SMTP(cfg.host, cfg.port, timeout=self.timeout_seconds)
        if cfg.use_tls:
            client.starttls()
        return client

    def _deliver_with_provider(
        self,
        cfg: SMTPProviderConfig,
        target: str,
        code: str,
        *,
        purpose: str,
        expires_in_s: int,
    ) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"Envision Verification Code ({purpose})"
        msg["From"] = cfg.from_email
        msg["To"] = target
        ttl_mins = max(1, int(expires_in_s) // 60)
        msg.set_content(
            f"Your Envision verification code for {purpose} is: {code}\n"
            f"This code expires in {ttl_mins} minute(s). If you did not request this, ignore it."
        )

        client = self._open_smtp_client(cfg)
        with client:
            if cfg.username and cfg.password:
                client.login(cfg.username, cfg.password)
            client.send_message(msg)

    def _roll_daily_quota_if_needed(self, state: _SMTPProviderState, today: str) -> None:
        if state.date_key != today:
            state.date_key = today
            state.sent_today = 0

    def send_otp(
        self,
        target: str,
        code: str,
        *,
        purpose: str,
        expires_in_s: int = 300,
        request_id: str = "",
    ) -> bool:
        if not self._configs:
            raise OTPProviderNotConfiguredError("SMTP pool is empty")

        recipient = str(target or "").strip().lower()
        if not recipient:
            raise OTPDeliveryError("Email target is required")

        n = len(self._configs)
        with self._lock:
            start_idx = self._rr_index
            self._rr_index = (self._rr_index + 1) % n

        tried_any = False
        for offset in range(n):
            idx = (start_idx + offset) % n
            cfg = self._configs[idx]
            today = self._date_fn()
            now = self._clock()

            with self._lock:
                state = self._states[idx]
                self._roll_daily_quota_if_needed(state, today)
                if state.sent_today >= cfg.daily_quota:
                    continue
                if now < state.circuit_open_until:
                    continue

            tried_any = True
            try:
                self._deliver_with_provider(
                    cfg,
                    recipient,
                    code,
                    purpose=purpose,
                    expires_in_s=expires_in_s,
                )
            except Exception as exc:
                with self._lock:
                    state = self._states[idx]
                    state.consecutive_failures += 1
                    circuit_opened = False
                    if state.consecutive_failures >= self.failure_threshold:
                        exponent = min(state.consecutive_failures - self.failure_threshold, 8)
                        delay = min(self.backoff_max_seconds, self.backoff_base_seconds * (2**exponent))
                        state.circuit_open_until = self._clock() + delay
                        circuit_opened = True
                _log_otp_event(
                    logging.WARNING,
                    "otp_smtp_provider_failed",
                    request_id=request_id,
                    provider=cfg.name,
                    target=_mask_target(recipient),
                    purpose=purpose,
                    circuit_opened=circuit_opened,
                    error_type=type(exc).__name__,
                )
                continue

            with self._lock:
                state = self._states[idx]
                self._roll_daily_quota_if_needed(state, self._date_fn())
                state.sent_today += 1
                state.consecutive_failures = 0
                state.circuit_open_until = 0.0

            _log_otp_event(
                logging.INFO,
                "otp_smtp_sent",
                request_id=request_id,
                provider=cfg.name,
                target=_mask_target(recipient),
                purpose=purpose,
            )
            return True

        reason = "all_providers_failed" if tried_any else "quota_or_circuit_exhausted"
        _log_otp_event(
            logging.ERROR,
            "otp_smtp_pool_exhausted",
            request_id=request_id,
            target=_mask_target(recipient),
            purpose=purpose,
            reason=reason,
        )
        raise OTPDeliveryError("Email OTP delivery unavailable; all SMTP providers exhausted or tripped")

    def provider_stats(self) -> list[dict[str, Any]]:
        """Return bounded, secret-free diagnostic status for each SMTP provider."""
        today = self._date_fn()
        now = self._clock()
        with self._lock:
            out: list[dict[str, Any]] = []
            for cfg, state in zip(self._configs, self._states):
                self._roll_daily_quota_if_needed(state, today)
                out.append(
                    {
                        "name": cfg.name,
                        "host": cfg.host,
                        "port": cfg.port,
                        "sent_today": state.sent_today,
                        "daily_quota": cfg.daily_quota,
                        "consecutive_failures": state.consecutive_failures,
                        "circuit_open": now < state.circuit_open_until,
                    }
                )
            return out


@dataclass(frozen=True)
class CapturedOTP:
    """In-memory captured OTP entry for dev/test verification."""

    target: str
    purpose: str
    code: str
    expires_in_s: int
    created_at: str


class DevConsoleOTPProvider(VerificationProvider):
    """Bounded in-memory + dev/test console OTP transport (never leaks OTPs in prod)."""

    channel = "dev"

    def __init__(self, *, is_prod: bool = False, max_captured: int = 500) -> None:
        self.is_prod = bool(is_prod)
        self.max_captured = max(1, int(max_captured))
        self._lock = threading.RLock()
        self._captured: deque[CapturedOTP] = deque(maxlen=self.max_captured)

    def send_otp(
        self,
        target: str,
        code: str,
        *,
        purpose: str,
        expires_in_s: int = 300,
        request_id: str = "",
    ) -> bool:
        if self.is_prod:
            _log_otp_event(
                logging.ERROR,
                "otp_dev_blocked_in_prod",
                request_id=request_id,
                target=_mask_target(target),
                purpose=purpose,
            )
            raise OTPProviderNotConfiguredError("Dev console OTP transport is disabled in production")

        clean_target = str(target or "").strip().lower()
        entry = CapturedOTP(
            target=clean_target,
            purpose=purpose,
            code=code,
            expires_in_s=int(expires_in_s),
            created_at=_utc_now().isoformat(),
        )
        with self._lock:
            self._captured.append(entry)

        _log_otp_event(
            logging.INFO,
            "otp_dev_dispatched",
            request_id=request_id,
            target=clean_target,
            purpose=purpose,
            code=code,
            expires_in_s=int(expires_in_s),
        )
        return True

    def get_latest(self, target: str, purpose: Optional[str] = None) -> Optional[CapturedOTP]:
        clean_target = str(target or "").strip().lower()
        with self._lock:
            for item in reversed(self._captured):
                if item.target == clean_target and (purpose is None or item.purpose == purpose):
                    return item
        return None

    def list_recent(self) -> list[CapturedOTP]:
        with self._lock:
            return list(self._captured)

    def clear(self) -> None:
        with self._lock:
            self._captured.clear()


@dataclass(frozen=True)
class OTPChallengeIssued:
    """Metadata returned when an OTP challenge is created and dispatched."""

    challenge_id: int
    channel: str
    expires_in_s: int


class OTPService:
    """ACID OTP challenge manager with salted SHA-256 hashing, lockout, and single-use burn."""

    def __init__(
        self,
        db: Database,
        settings: Optional[Settings] = None,
        *,
        providers: Optional[Mapping[str, VerificationProvider]] = None,
        ttl_seconds: int = 300,
        max_attempts: int = 5,
        token_ttl_seconds: int = 900,
        clock_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.token_ttl_seconds = max(60, int(token_ttl_seconds))
        self._now_fn = clock_fn or _utc_now
        self._hmac_key = hashlib.sha256(
            f"otp_verify:{self.settings.jwt_secret}".encode("utf-8")
        ).digest()
        self._consumed_tokens_cache = BoundedTTLCache(
            max_entries=10000,
            default_ttl=float(self.token_ttl_seconds),
        )

        configured: dict[str, VerificationProvider] = {}
        if not self.settings.is_prod:
            configured["dev"] = DevConsoleOTPProvider(is_prod=False)
        if self.settings.telegram_bot_token.strip():
            configured["telegram"] = TelegramOTPProvider(self.settings.telegram_bot_token)
        if self.settings.parsed_smtp_pool:
            configured["email"] = MultiSMTPPoolProvider(self.settings.parsed_smtp_pool)
        if providers:
            configured.update(providers)
        self._providers = configured

    def get_provider(self, channel: str) -> VerificationProvider:
        if self.settings.is_prod and channel == "dev":
            raise OTPProviderNotConfiguredError("Dev OTP channel is disabled in production")
        provider = self._providers.get(channel)
        if provider is None:
            raise OTPProviderNotConfiguredError(f"OTP provider for channel '{channel}' is not configured")
        return provider

    @property
    def dev_provider(self) -> Optional[DevConsoleOTPProvider]:
        prov = self._providers.get("dev")
        return prov if isinstance(prov, DevConsoleOTPProvider) else None

    @staticmethod
    def _normalize_target(target: str) -> str:
        clean = str(target or "").strip().lower()
        if not clean:
            raise OTPVerificationError("INVALID_TARGET", "OTP target is required", 400)
        return clean

    @staticmethod
    def _hash_otp(salt: str, target: str, purpose: str, code: str) -> str:
        material = f"{salt}:{target}:{purpose}:{code}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    def _mint_verification_token(
        self,
        *,
        challenge_id: int,
        target: str,
        purpose: str,
        now_dt: datetime,
        channel: str = "",
        bound_target: Optional[str] = None,
    ) -> str:
        iat = int(now_dt.timestamp())
        exp = iat + self.token_ttl_seconds
        payload: dict[str, Any] = {
            "cid": int(challenge_id),
            "t": target,
            "p": purpose,
            "c": channel,
            "jti": secrets.token_urlsafe(16),
            "iat": iat,
            "exp": exp,
        }
        if bound_target:
            payload["bt"] = str(bound_target).strip().lower()
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"v1.{payload_b64}".encode("ascii")
        sig_b64 = _b64url_encode(hmac.new(self._hmac_key, signing_input, hashlib.sha256).digest())
        return f"v1.{payload_b64}.{sig_b64}"

    def request_otp(
        self,
        target: str,
        channel: str,
        purpose: str,
        *,
        request_id: str = "",
        now: Optional[datetime] = None,
    ) -> OTPChallengeIssued:
        if channel not in VALID_OTP_CHANNELS:
            raise OTPError("INVALID_CHANNEL", f"Unsupported OTP channel: {channel}", 400)
        if purpose not in VALID_OTP_PURPOSES:
            raise OTPError("INVALID_PURPOSE", f"Unsupported OTP purpose: {purpose}", 400)

        provider = self.get_provider(channel)
        norm_target = self._normalize_target(target)
        now_dt = now or self._now_fn()
        now_iso = now_dt.isoformat()
        expires_at_iso = (now_dt + timedelta(seconds=self.ttl_seconds)).isoformat()

        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        otp_hash = self._hash_otp(salt, norm_target, purpose, code)

        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE otp_challenges
                SET consumed_at = ?
                WHERE target = ? AND purpose = ? AND consumed_at IS NULL
                """,
                (now_iso, norm_target, purpose),
            )
            challenge_id = conn.insert_and_get_id(
                """
                INSERT INTO otp_challenges (
                    target, channel, purpose, otp_hash, salt, attempts, max_attempts, expires_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    norm_target,
                    channel,
                    purpose,
                    otp_hash,
                    salt,
                    self.max_attempts,
                    expires_at_iso,
                ),
            )

        try:
            ok = provider.send_otp(
                norm_target,
                code,
                purpose=purpose,
                expires_in_s=self.ttl_seconds,
                request_id=request_id,
            )
            if not ok:
                raise OTPDeliveryError("OTP provider declined delivery")
        except Exception:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE otp_challenges SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                    (self._now_fn().isoformat(), challenge_id),
                )
            raise

        _log_otp_event(
            logging.INFO,
            "otp_challenge_issued",
            request_id=request_id,
            challenge_id=challenge_id,
            channel=channel,
            purpose=purpose,
            target=_mask_target(norm_target),
            expires_in_s=self.ttl_seconds,
        )
        return OTPChallengeIssued(
            challenge_id=challenge_id,
            channel=channel,
            expires_in_s=self.ttl_seconds,
        )

    def verify_otp(
        self,
        target: str,
        purpose: str,
        code: str,
        *,
        request_id: str = "",
        now: Optional[datetime] = None,
    ) -> str:
        if purpose not in VALID_OTP_PURPOSES:
            raise OTPVerificationError("INVALID_PURPOSE", f"Unsupported OTP purpose: {purpose}", 400)

        norm_target = self._normalize_target(target)
        clean_code = str(code or "").strip()
        if not clean_code:
            raise OTPVerificationError("OTP_INVALID", "Verification code is required", 400)

        now_dt = now or self._now_fn()
        now_iso = now_dt.isoformat()

        failure_exc: Optional[OTPVerificationError] = None
        burned_challenge_id: Optional[int] = None
        burned_channel: str = ""

        with self.db.transaction() as conn:
            row = conn.fetchone_for_update(
                """
                SELECT id, channel, otp_hash, salt, attempts, max_attempts, expires_at, consumed_at
                FROM otp_challenges
                WHERE target = ? AND purpose = ? AND consumed_at IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (norm_target, purpose),
            )

            if row is None:
                failure_exc = OTPVerificationError(
                    "OTP_INVALID",
                    "Invalid or expired verification code",
                    400,
                )
            else:
                challenge_id = int(row["id"])
                attempts = int(row["attempts"])
                max_att = int(row["max_attempts"])
                expires_dt = _parse_utc_timestamp(row["expires_at"])

                if expires_dt <= now_dt:
                    conn.execute(
                        "UPDATE otp_challenges SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                        (now_iso, challenge_id),
                    )
                    failure_exc = OTPVerificationError(
                        "OTP_EXPIRED",
                        "Verification code has expired",
                        400,
                    )
                elif attempts >= max_att:
                    conn.execute(
                        "UPDATE otp_challenges SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                        (now_iso, challenge_id),
                    )
                    failure_exc = OTPVerificationError(
                        "OTP_MAX_ATTEMPTS",
                        "Maximum OTP verification attempts exceeded; please request a new code",
                        429,
                    )
                else:
                    expected_hash = self._hash_otp(str(row["salt"]), norm_target, purpose, clean_code)
                    if not hmac.compare_digest(expected_hash, str(row["otp_hash"])):
                        new_attempts = attempts + 1
                        conn.execute(
                            """
                            UPDATE otp_challenges
                            SET attempts = attempts + 1,
                                consumed_at = CASE WHEN attempts + 1 >= max_attempts THEN ? ELSE consumed_at END
                            WHERE id = ? AND consumed_at IS NULL
                            """,
                            (now_iso, challenge_id),
                        )
                        if new_attempts >= max_att:
                            failure_exc = OTPVerificationError(
                                "OTP_MAX_ATTEMPTS",
                                "Maximum OTP verification attempts exceeded; code invalidated",
                                429,
                            )
                        else:
                            failure_exc = OTPVerificationError(
                                "OTP_INVALID",
                                "Invalid verification code",
                                400,
                            )
                    else:
                        cur = conn.execute(
                            "UPDATE otp_challenges SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                            (now_iso, challenge_id),
                        )
                        if int(getattr(cur, "rowcount", 0) or 0) != 1:
                            failure_exc = OTPVerificationError(
                                "OTP_ALREADY_USED",
                                "Verification code has already been used",
                                400,
                            )
                        else:
                            burned_challenge_id = challenge_id
                            burned_channel = str(row.get("channel") or "")

        if failure_exc is not None:
            _log_otp_event(
                logging.WARNING,
                "otp_verify_failed",
                request_id=request_id,
                purpose=purpose,
                target=_mask_target(norm_target),
                code=failure_exc.code,
            )
            raise failure_exc

        assert burned_challenge_id is not None
        verification_token = self._mint_verification_token(
            challenge_id=burned_challenge_id,
            target=norm_target,
            purpose=purpose,
            now_dt=now_dt,
            channel=burned_channel,
        )
        _log_otp_event(
            logging.INFO,
            "otp_verify_succeeded",
            request_id=request_id,
            challenge_id=burned_challenge_id,
            purpose=purpose,
            target=_mask_target(norm_target),
        )
        return verification_token

    def verify_and_consume_verification_token(
        self,
        token: str,
        *,
        expected_target: str,
        expected_purpose: str,
        conn: Optional[DBConnection] = None,
        now: Optional[datetime] = None,
        allow_telegram_target: bool = False,
    ) -> dict[str, Any]:
        """Validate signed single-use `verification_token` and burn it atomically."""
        if not isinstance(token, str) or not token.strip():
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Invalid OTP verification token", 400)

        parts = token.strip().split(".")
        if len(parts) != 3 or parts[0] != "v1" or not parts[1] or not parts[2]:
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Malformed OTP verification token", 400)

        signing_input = f"v1.{parts[1]}".encode("ascii")
        expected_sig = hmac.new(self._hmac_key, signing_input, hashlib.sha256).digest()
        try:
            actual_sig = _b64url_decode(parts[2])
        except Exception as exc:
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Malformed OTP verification token signature", 400) from exc

        if not hmac.compare_digest(expected_sig, actual_sig):
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Invalid OTP verification token signature", 400)

        try:
            payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        except Exception as exc:
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Malformed OTP verification token payload", 400) from exc

        if not isinstance(payload, dict):
            raise OTPVerificationError("INVALID_OTP_TOKEN", "Malformed OTP verification token payload", 400)

        norm_target = self._normalize_target(expected_target)
        now_dt = now or self._now_fn()
        now_ts = int(now_dt.timestamp())

        exp = payload.get("exp")
        jti = payload.get("jti")
        tok_target = str(payload.get("t") or "").strip().lower()
        tok_purpose = str(payload.get("p") or "").strip()
        tok_channel = str(payload.get("c") or "").strip().lower()
        tok_bound_target = str(payload.get("bt") or "").strip().lower()

        if isinstance(exp, bool) or not isinstance(exp, int) or exp <= now_ts:
            raise OTPVerificationError("OTP_TOKEN_EXPIRED", "OTP verification token has expired", 400)
        if not isinstance(jti, str) or not jti.strip():
            raise OTPVerificationError("INVALID_OTP_TOKEN", "OTP verification token missing jti", 400)
        # Never allow an unbound Telegram chat_id token to bypass email ownership checks.
        target_matches = tok_target == norm_target or (
            allow_telegram_target
            and tok_channel == "telegram"
            and bool(tok_bound_target)
            and tok_bound_target == norm_target
        )
        if not target_matches or tok_purpose != expected_purpose:
            raise OTPVerificationError("INVALID_OTP_TOKEN", "OTP verification token target or purpose mismatch", 400)

        if self._consumed_tokens_cache.get(jti) is True:
            raise OTPVerificationError("OTP_TOKEN_ALREADY_USED", "OTP verification token has already been used", 400)

        if conn is not None:
            exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
            target_hash = hashlib.sha256(norm_target.encode("utf-8")).hexdigest()
            try:
                with conn.savepoint():
                    conn.execute(
                        """
                        INSERT INTO idempotency_keys (
                            actor_key, endpoint, key, payload_hash, status_code, response_json, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "otp_vtok",
                            f"otp:{expected_purpose}",
                            jti,
                            target_hash,
                            200,
                            json.dumps({"consumed": True, "challenge_id": payload.get("cid")}),
                            exp_iso,
                        ),
                    )
            except DuplicateRecordError as exc:
                self._consumed_tokens_cache.set(jti, True, ttl_seconds=max(1.0, float(exp - now_ts)))
                raise OTPVerificationError(
                    "OTP_TOKEN_ALREADY_USED",
                    "OTP verification token has already been used",
                    400,
                ) from exc

        self._consumed_tokens_cache.set(jti, True, ttl_seconds=max(1.0, float(exp - now_ts)))
        return payload
