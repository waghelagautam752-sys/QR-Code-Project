# Optional WhatsApp phone verification

The README MVP assumes no OTP. This adds an opt-in WhatsApp number check **after student login**. It does not gate QR access or prove college membership, replace a password, or act as MFA. The branch doesn't assume any OpenCode-only plan. Clarify requirements before making OTP mandatory.

## Three computers, one sender

```text
Student phones / desk browsers (computers 1, 2, 3)
                  │ HTTPS
                  ▼
         Envision API (host or managed)
                  │
         One shared PostgreSQL database
                  ▲
        One supervised WhatsApp worker ──▶ Meta WhatsApp Cloud API

Meta delivery webhook ──▶ Envision HTTPS API
```

The three computers can be browsers only. Run the sender on one always-on computer (or hosted service), not as a browser tab or a serverless background task. It can share a host with the API. All app replicas and the sender use the same PostgreSQL database and OTP key; do not replicate the SQLite file across desks. Start with one worker, with bounded HTTP concurrency. A stopped worker leaves queued work in the database; claimed but uncertain sends are not automatically replayed. This limits duplicate-send risk but cannot guarantee exactly-once delivery. The code expiry starts on first claim (five minutes), not when a job joins the queue; stale or superseded queued jobs are skipped. If an older request is already in flight when a resend supersedes it, the old text may still arrive but will not verify.

Use WhatsApp Manager to create and monitor the number and approved template. The sender uses the **official Cloud API**, not WhatsApp Web/Desktop automation. There is deliberately no bulk-send endpoint or import/unsolicited send path: a signed-in student explicitly requests a code for their own number.

## Sizing and rollout

| Target | Mean sends/sec before retries and latency |
|---|---:|
| 2,000 over one hour | 0.56 |
| 2,000 over ten minutes | 3.34 |
| 2,000 over five minutes | 6.67 |
| 2,000 over one minute | 33.34 |

1. In WhatsApp Manager, confirm the current business-initiated messaging allowance (including where it is scoped/shared), phone-number throughput, account quality, and recipient-level limits. The specific allowance depends on the account; no allowance is inferred from the number of computers. Check Meta's [Cloud API overview](https://developers.facebook.com/docs/whatsapp/cloud-api/overview) and [messaging limits](https://developers.facebook.com/docs/whatsapp/messaging-limits/). A website request does not open a WhatsApp customer service window. Meta documents a starting allowance of 250 unique recipients outside that window per rolling 24 hours, shared across the portfolio. Exactly 2,000 remaining slots leave no room for other unique recipients; verify headroom before the event. Meta's documented default throughput of up to 80 messages/sec per business number is a separate limit.
2. `WHATSAPP_OTP_DAILY_CAP` is a conservative **local request budget**, not Meta's unique-recipient count. It counts accepted requests in a trailing 25-hour buffer (24 hours plus maximum queue age), including resends, failed sends and expired requests; idempotent replays don't add to it. Set it below your remaining usable Meta allowance. The queue also limits per-account and per-number requests to three per hour with a 60-second cooldown, and each challenge to five guesses.
3. `WHATSAPP_OTP_MPS` is a shared send-attempt pace and covers retries too. Explicit throttles pause the shared pacer and retry at most twice, honoring a numeric `Retry-After` where present. Timeouts and unconfirmed provider acceptance are not retried blindly. For 2,000 in five minutes, start testing at `WHATSAPP_OTP_MPS=8` (about 4m10s to dispatch 2,000 with no pauses), if the account supports it. The sample environment's 250-request cap and 2/sec pace are intentionally conservative; confirm your Meta headroom and billing budget before raising them. Size `WHATSAPP_WORKER_CONCURRENCY` from the target pace × measured API latency in seconds, plus headroom. Measure delivery and queue age rather than assuming the configured rate is achieved. A sustained lack of capacity is surfaced as a busy or expired request.
4. Rehearse behind real HTTPS. Existing SlowAPI defaults are IP-based: many students may share a campus NAT. Validate reverse-proxy client-IP handling, shared Redis limits for API replicas, and login/OTP headroom for that NAT before the event. The existing login and signup routes each allow only five requests per minute per IP, so shared-IP onboarding needs an explicit rate-limit policy review or pre-event registration; OTP queue capacity alone will not solve it. Don't simply disable limits. Have a separate event check-in fallback if WhatsApp is down or recipients cannot receive it.

## Cost

For ordinary website-triggered OTPs, budget for every delivered **Authentication** template: Meta's free monthly service-message allowance does not apply. Test accounts can send test templates without a payment method, but are not a production option. Use Meta's [rate card and pricing rules](https://developers.facebook.com/docs/whatsapp/pricing/#rate-cards-and-volume-tiers) for the recipient market and billing currency, including the Authentication-International rate if it applies. Estimate cost by multiplying deliveries in each market by the applicable rate; add any delivered resends and taxes. Self-hosting the worker does not change Meta's charges.

## Deploy

1. Set up a Meta WhatsApp Business Account, a Cloud API phone number, and an approved **Authentication** template with a **Copy Code** button at index 0. Match the template language and five-minute code expiry. Create a narrowly scoped server credential (`whatsapp_business_messaging` for the sender). Follow Meta's opt-in and billing requirements.
2. Build the existing base schema, then apply `database/whatsapp_otp.sql` to the same PostgreSQL instance before enabling the flag:
   ```sh
   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -1 -f database/whatsapp_otp.sql
   ```
   For local file-backed SQLite only, app startup applies the migration when enabled. Do not use existing demo logins or sample passwords with real traffic: remove demo accounts if already seeded, and ensure only intended students can register/use the deployment. The OTP-enabled entrypoint does not auto-seed. Current signup rules do not enforce a college roster or verify the email; address that before public or mandatory OTP rollout.
3. On both the API and worker set `WHATSAPP_OTP_ENABLED=1`, `DATABASE_URL`, the same `WHATSAPP_OTP_KEY` (generate with `openssl rand -hex 32`), and the same quota/queue settings. Configure a **different** strong `JWT_SECRET` on the API. On the worker set `WHATSAPP_GRAPH_VERSION`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_TEMPLATE_NAME`, `WHATSAPP_TEMPLATE_LANGUAGE`, and optionally `WHATSAPP_WORKER_CONCURRENCY`. Export settings via the service manager or inject them as secrets; Python does not automatically source `.env`.
4. On the API set `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET` and `WHATSAPP_WEBHOOK_VERIFY_TOKEN` (random and separate). In Meta set the public HTTPS callback to `/api/v1/whatsapp-otp/webhook`, using that verify token, and subscribe to `messages`. The endpoint checks Meta's signature and correlates status via the opaque job ID. Avoid logging webhook verification query strings, request bodies, phone numbers, codes or secrets.
5. Run the API as usual. Run `python -m backend.whatsapp_worker` in a supervised service with restarts, correct environment and time synchronization. On the student portal request and verify a code **to a consenting test number first**. Check accepted versus delivered/failed status. Accepted is not delivered.
6. Monitor backlog and age, throttle/unknown/failure trends from the worker and callback status, and quality/account limits in WhatsApp Manager. Stop the worker to pause outbound traffic. For a prolonged pause also disable intake; do not resume against old pending requests unless they are still useful. Protect the DB/backups: numbers are temporarily stored in cleartext for dispatch and cleared on terminal processing/cleanup, and verification history retains keyed recipient hashes. Schedule worker cleanup and define a retention policy before deployment. Rotate the OTP key only after draining or invalidating outstanding challenges; rotation also changes recipient hashes used for throttling.

## Test without real sends

```sh
python -m pytest -q
# Optional: fresh schema per case, against a disposable PostgreSQL instance.
OTP_TEST_POSTGRES_URL='postgresql://…' python -m pytest -q backend/tests/test_whatsapp_otp.py
```

The dry run uses a fake clock and `httpx.MockTransport` for 2,001 distinct OTP jobs at eight claims/sec (about 4m10s simulated). It validates queue behavior, payload shape, pacing, and duplicate prevention; it is not a throughput benchmark or evidence of Meta approval, deliverability, or performance on the three event computers. For the five-minute goal, measure actual time from request to the `delivered` webhook in a live pilot; an API acceptance response alone does not meet the delivery target.
