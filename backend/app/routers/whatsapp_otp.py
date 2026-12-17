"""Student phone verification and signed Meta delivery callbacks."""

import hashlib
import hmac
import json
import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..otp import OTPLimit, OTPQueue
from ..rate_limit import limiter
from ..security import AuthenticatedUser, require_student

router = APIRouter(prefix="/api/v1/whatsapp-otp", tags=["WhatsApp OTP"])


class SendRequest(BaseModel):
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$", max_length=16)
    request_id: UUID
    consent: bool


class VerifyRequest(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$", min_length=6, max_length=6)


def queue(request: Request):
    service = request.app.state.otp_queue
    if service is None:
        raise HTTPException(404, "WhatsApp verification is not enabled")
    return service


@router.get("/enabled")
def enabled(request: Request, user: AuthenticatedUser = Depends(require_student)):
    service = request.app.state.otp_queue
    return {"enabled": service is not None, "latest": service.latest(user.id) if service else None}


@router.post("/challenges", status_code=202)
def enqueue(payload: SendRequest, service: OTPQueue = Depends(queue), user: AuthenticatedUser = Depends(require_student)):
    if not payload.consent:
        raise HTTPException(400, "Consent is required to send a WhatsApp code")
    try:
        job_id = service.enqueue(user.id, payload.phone, str(payload.request_id))
    except OTPLimit as exc:
        raise HTTPException(429, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"challenge_id": job_id}


@router.get("/challenges/{challenge_id}")
def status(challenge_id: UUID, service: OTPQueue = Depends(queue), user: AuthenticatedUser = Depends(require_student)):
    result = service.status(user.id, challenge_id.hex)
    if result is None:
        raise HTTPException(404, "Challenge not found")
    return {"status": result}


@router.post("/challenges/{challenge_id}/verify")
def verify(challenge_id: UUID, payload: VerifyRequest, service: OTPQueue = Depends(queue), user: AuthenticatedUser = Depends(require_student)):
    if not service.verify(user.id, challenge_id.hex, payload.code):
        raise HTTPException(400, "Code is invalid, expired, or no longer usable")
    return {"verified": True}


@router.get("/webhook")
@limiter.exempt
def webhook_check(request: Request, service: OTPQueue = Depends(queue)):
    token = os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN")
    query = request.query_params
    if not token or query.get("hub.mode") != "subscribe" or not hmac.compare_digest(
        token.encode(), query.get("hub.verify_token", "").encode()
    ):
        raise HTTPException(403, "Webhook verification failed")
    return PlainTextResponse(query.get("hub.challenge", ""))


@router.post("/webhook", status_code=204)
@limiter.exempt
async def webhook_status(request: Request, service: OTPQueue = Depends(queue)):
    secret = os.getenv("WHATSAPP_APP_SECRET")
    if not secret:
        raise HTTPException(404, "Webhook not configured")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256 * 1024:
            raise HTTPException(413, "Webhook payload too large")
        body.extend(chunk)
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("X-Hub-Signature-256", "").encode()):
        raise HTTPException(403, "Invalid webhook signature")
    try:
        payload = json.loads(body)
        if payload.get("object") == "whatsapp_business_account":
            for entry in payload.get("entry", []):
                for change in entry.get("changes", []):
                    value = change.get("value", {})
                    if (change.get("field") != "messages" or value.get("metadata", {}).get("phone_number_id")
                            != os.getenv("WHATSAPP_PHONE_NUMBER_ID") or not os.getenv("WHATSAPP_PHONE_NUMBER_ID")):
                        continue
                    for item in value.get("statuses", []):
                        job_id = item.get("biz_opaque_callback_data")
                        state = item.get("status")
                        if isinstance(job_id, str) and len(job_id) == 32 and isinstance(state, str):
                            await run_in_threadpool(service.record_delivery, job_id, state)
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(400, "Invalid webhook payload") from exc
    return Response(status_code=204)
