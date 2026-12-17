"""Shared queue and single-use WhatsApp phone challenges."""

from dataclasses import dataclass, field
import hashlib
import hmac
import os
import time
from uuid import uuid4

from .db import Database


@dataclass(frozen=True)
class OTPConfig:
    key: str = field(repr=False)
    per_day: int = 250
    sends_per_second: float = 2
    queue_seconds: int = 900
    code_seconds: int = 300

    @classmethod
    def from_env(cls):
        if os.getenv("WHATSAPP_OTP_ENABLED") != "1":
            return None
        config = cls(
            key=os.environ["WHATSAPP_OTP_KEY"],
            per_day=int(os.getenv("WHATSAPP_OTP_DAILY_CAP", "250")),
            sends_per_second=float(os.getenv("WHATSAPP_OTP_MPS", "2")),
            queue_seconds=int(os.getenv("WHATSAPP_OTP_QUEUE_SECONDS", "900")),
        )
        if (len(config.key.encode()) < 32 or config.per_day < 1
                or not 0.1 <= config.sends_per_second <= 100 or not 60 <= config.queue_seconds <= 3600):
            raise ValueError("Invalid WhatsApp OTP configuration")
        return config


class OTPLimit(Exception):
    pass


class OTPQueue:
    def __init__(self, db: Database, config: OTPConfig, clock=time.time):
        self.db = db
        self.config = config
        self.clock = clock
        self.lock = " FOR UPDATE" if db.is_postgres else ""

    def _digest(self, kind, value):
        return hmac.new(self.config.key.encode(), f"{kind}:{value}".encode(), hashlib.sha256).digest()

    def code(self, job_id):
        return f"{int.from_bytes(self._digest('code', job_id), 'big') % 1_000_000:06d}"

    def enqueue(self, user_id, phone, request_key):
        recipient = self._digest("phone", phone).hex()
        with self.db.transaction() as conn:
            conn.fetchone("SELECT id FROM whatsapp_pacer WHERE id = 1" + self.lock)
            now = self.clock()
            previous = conn.fetchone(
                "SELECT id, recipient FROM whatsapp_otp WHERE user_id = ? AND request_key = ?",
                (user_id, request_key),
            )
            if previous:
                if previous["recipient"] != recipient:
                    raise ValueError("Idempotency key already used for a different phone")
                return previous["id"]
            recent = conn.fetchone(
                """SELECT COUNT(*) AS n, MAX(created_at) AS newest FROM whatsapp_otp
                   WHERE created_at > ? AND (user_id = ? OR recipient = ?)""",
                (now - 3600, user_id, recipient),
            )
            if recent["n"] >= 3 or (recent["newest"] is not None and recent["newest"] > now - 60):
                raise OTPLimit("Please wait before requesting another code")
            # Include the maximum possible queue delay so a job crossing the window still counts.
            day = conn.fetchone("SELECT COUNT(*) AS n FROM whatsapp_otp WHERE created_at > ?", (now - 86400 - 3600,))
            if day["n"] >= self.config.per_day:
                raise OTPLimit("WhatsApp verification capacity reached; try again later")
            # Don't admit more work than the configured pacing can theoretically drain in time.
            backlog = conn.fetchone(
                "SELECT COUNT(*) AS n FROM whatsapp_otp WHERE state = 'queued' AND superseded = 0 AND queue_until > ?", (now,)
            )
            if backlog["n"] >= max(1, int(self.config.queue_seconds * self.config.sends_per_second * 0.8)):
                raise OTPLimit("WhatsApp verification queue is busy; try again later")
            conn.execute(
                """UPDATE whatsapp_otp SET superseded = 1, phone = NULL
                   WHERE user_id = ? AND verified_at IS NULL AND superseded = 0""",
                (user_id,),
            )
            job_id = uuid4().hex
            conn.execute(
                """INSERT INTO whatsapp_otp (id, user_id, request_key, recipient, phone, created_at,
                   queue_until, due_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, user_id, request_key, recipient, phone, now, now + self.config.queue_seconds, now),
            )
            return job_id

    def claim_next(self):
        """Return (job, wait_seconds), using the shared pacer rather than busy polling."""
        with self.db.transaction() as conn:
            pacer = conn.fetchone("SELECT next_at FROM whatsapp_pacer WHERE id = 1" + self.lock)
            now = self.clock()
            if pacer["next_at"] > now:
                return None, min(pacer["next_at"] - now, 0.5)
            job = conn.fetchone(
                """SELECT id, phone, attempts, queue_until, expires_at FROM whatsapp_otp
                   WHERE state = 'queued' AND superseded = 0 AND queue_until > ?
                     AND due_at <= ? AND (expires_at IS NULL OR expires_at > ?)
                   ORDER BY due_at, created_at, id LIMIT 1""",
                (now, now, now),
            )
            if not job:
                return None, 0.25
            conn.execute("UPDATE whatsapp_pacer SET next_at = ? WHERE id = 1", (now + 1 / self.config.sends_per_second,))
            conn.execute(
                """UPDATE whatsapp_otp SET state = 'sending', attempts = attempts + 1, claimed_at = ?,
                   expires_at = COALESCE(expires_at, ?) WHERE id = ?""",
                (now, now + self.config.code_seconds, job["id"]),
            )
            job["attempts"] += 1
            return job, 0

    def finish(self, job, outcome, retry_after=0):
        with self.db.transaction() as conn:
            if outcome == "throttled":
                now = self.clock()
                due = now + max(retry_after, 2 ** job["attempts"])
                conn.execute("UPDATE whatsapp_pacer SET next_at = ? WHERE id = 1 AND next_at < ?", (due, due))
                if job["attempts"] < 3 and conn.execute(
                    """UPDATE whatsapp_otp SET state = 'queued', due_at = ? WHERE id = ?
                       AND state = 'sending' AND superseded = 0 AND verified_at IS NULL
                       AND queue_until > ? AND expires_at > ?""",
                    (due, job["id"], due, due),
                ).rowcount:
                    return
                outcome = "failed"
            conn.execute(
                "UPDATE whatsapp_otp SET state = ?, phone = NULL WHERE id = ? AND state = 'sending'",
                (outcome, job["id"]),
            )

    def cleanup(self):
        now = self.clock()
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE whatsapp_otp SET state = 'expired', phone = NULL WHERE state = 'queued'
                   AND (queue_until <= ? OR expires_at <= ? OR superseded = 1)""", (now, now),
            )
            conn.execute(
                "UPDATE whatsapp_otp SET state = 'unknown', phone = NULL WHERE state = 'sending' AND claimed_at < ?",
                (now - 120,),
            )
            # Keep rate-limit/idempotency history for 48h, and the last successful proof per user.
            conn.execute("DELETE FROM whatsapp_otp WHERE created_at < ? AND verified_at IS NULL", (now - 172800,))
            conn.execute("DELETE FROM whatsapp_otp WHERE verified_at IS NOT NULL AND superseded = 1 AND created_at < ?", (now - 172800,))

    def latest(self, user_id):
        with self.db.connection() as conn:
            row = conn.fetchone(
                """SELECT id, state, delivery, queue_until, expires_at, superseded, verified_at FROM whatsapp_otp
                   WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 1""", (user_id,),
            )
        return {"challenge_id": row["id"], "status": self._status(row)} if row else None

    def status(self, user_id, job_id):
        with self.db.connection() as conn:
            row = conn.fetchone(
                """SELECT state, delivery, queue_until, expires_at, superseded, verified_at FROM whatsapp_otp
                   WHERE id = ? AND user_id = ?""", (job_id, user_id),
            )
        return self._status(row) if row else None

    def _status(self, row):
        if row["verified_at"] is not None:
            return "verified"
        now = self.clock()
        if (row["superseded"] or (row["expires_at"] is not None and row["expires_at"] <= now)
                or (row["state"] == "queued" and row["queue_until"] <= now)):
            return "expired"
        return row["delivery"] or row["state"]

    def verify(self, user_id, job_id, code):
        with self.db.transaction() as conn:
            # The pacer is also the issuance mutex; lock order matches enqueue/claim/finish.
            conn.fetchone("SELECT id FROM whatsapp_pacer WHERE id = 1" + self.lock)
            row = conn.fetchone(
                """SELECT expires_at, guesses, state, delivery, superseded, verified_at FROM whatsapp_otp
                   WHERE id = ? AND user_id = ?""" + self.lock, (job_id, user_id),
            )
            now = self.clock()
            if (not row or row["superseded"] or row["verified_at"] is not None or row["guesses"] >= 5
                    or row["expires_at"] is None or row["expires_at"] <= now
                    or (row["state"] not in {"sending", "accepted", "unknown"}
                        and row["delivery"] not in {"sent", "delivered", "read"})):
                return False
            if not hmac.compare_digest(self.code(job_id), code):
                conn.execute("UPDATE whatsapp_otp SET guesses = guesses + 1 WHERE id = ?", (job_id,))
                return False
            conn.execute("UPDATE whatsapp_otp SET superseded = 1 WHERE user_id = ? AND verified_at IS NOT NULL", (user_id,))
            conn.execute("UPDATE whatsapp_otp SET verified_at = ?, phone = NULL WHERE id = ?", (now, job_id))
            return True

    def record_delivery(self, job_id, state):
        ranks = {"sent": 1, "failed": 2, "delivered": 3, "read": 4}
        if state not in ranks:
            return
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE whatsapp_otp SET delivery = ?, delivery_rank = ? WHERE id = ? AND delivery_rank < ? AND attempts > 0",
                (state, ranks[state], job_id, ranks[state]),
            )
