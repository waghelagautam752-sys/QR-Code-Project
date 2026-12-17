"""Run one supervised sender with `python -m backend.whatsapp_worker`."""

from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import signal
from threading import Event
import time

import httpx

from .app.config import get_settings
from .app.db import Database
from .app.otp import OTPConfig, OTPQueue

LOG = logging.getLogger(__name__)
# Cloud API throughput, recipient-pair, and application rate limits.
THROTTLE_CODES = {4, 80007, 130429, 131056}


class CloudSender:
    def __init__(self, client, *, version, phone_id, token, template, language):
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", version) or not re.fullmatch(r"[0-9]+", phone_id):
            raise ValueError("Expected a Graph version (vX.Y) and numeric phone number ID")
        self.client = client
        self.url = f"https://graph.facebook.com/{version}/{phone_id}/messages"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.template = template
        self.language = language

    def send(self, job_id, phone, code):
        param = {"type": "text", "text": code}
        try:
            response = self.client.post(self.url, headers=self.headers, json={
                "messaging_product": "whatsapp",
                "to": phone.removeprefix("+"),
                "type": "template",
                "biz_opaque_callback_data": job_id,
                "template": {
                    "name": self.template,
                    "language": {"code": self.language},
                    "components": [
                        {"type": "body", "parameters": [param]},
                        {"type": "button", "sub_type": "url", "index": "0", "parameters": [param]},
                    ],
                },
            })
        except httpx.RequestError:
            return "unknown", 0
        try:
            payload = response.json()
            error = payload.get("error", {}).get("code")
        except (ValueError, TypeError, AttributeError):
            payload, error = {}, None
        if response.status_code == 429 or (isinstance(error, int) and error in THROTTLE_CODES):
            retry = response.headers.get("Retry-After", "")
            return "throttled", int(retry) if re.fullmatch(r"[0-9]{1,9}", retry) else 5
        if response.is_success and payload.get("messages"):
            return "accepted", 0
        if 400 <= response.status_code < 500:
            return "failed", 0
        # A timeout, 5xx or malformed success can occur after Meta accepts the send.
        return "unknown", 0


def dispatch(queue, sender, job):
    outcome, retry_after = sender.send(job["id"], job["phone"], queue.code(job["id"]))
    queue.finish(job, outcome, retry_after)
    if outcome != "accepted":
        LOG.warning("WhatsApp send outcome=%s", outcome)
    return outcome


def run(queue, sender, stop, concurrency):
    pending = set()
    cleanup_at = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        while not stop.is_set():
            for task in tuple(pending):
                if task.done():
                    pending.remove(task)
                    task.result()  # Fail fast; supervisor restarts, in-flight jobs are not retried.
            if time.monotonic() >= cleanup_at:
                queue.cleanup()
                cleanup_at = time.monotonic() + 10
            if len(pending) >= concurrency:
                stop.wait(min(0.05, 0.25 / queue.config.sends_per_second))
                continue
            job, delay = queue.claim_next()
            if job:
                pending.add(pool.submit(dispatch, queue, sender, job))
            else:
                stop.wait(delay)
        for task in pending:
            task.result()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = OTPConfig.from_env()
    if not config:
        raise SystemExit("WHATSAPP_OTP_ENABLED=1 is required")
    concurrency = int(os.getenv("WHATSAPP_WORKER_CONCURRENCY", "4"))
    if not 1 <= concurrency <= 32:
        raise SystemExit("WHATSAPP_WORKER_CONCURRENCY must be 1–32")
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    db = Database(get_settings().database_url)
    with httpx.Client(timeout=10, trust_env=False) as client:
        sender = CloudSender(
            client, version=os.environ["WHATSAPP_GRAPH_VERSION"],
            phone_id=os.environ["WHATSAPP_PHONE_NUMBER_ID"], token=os.environ["WHATSAPP_ACCESS_TOKEN"],
            template=os.environ["WHATSAPP_TEMPLATE_NAME"], language=os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
        )
        LOG.info("WhatsApp OTP sender started")
        run(OTPQueue(db, config), sender, stop, concurrency)


if __name__ == "__main__":
    main()
