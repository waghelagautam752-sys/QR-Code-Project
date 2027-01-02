# Frontend User Workflow & Backend Interaction Guide

This document explains every user journey in the **Envision Arena** frontend (`frontend/*.html`, `frontend/js/*.js`) and how each screen communicates with the FastAPI backend through the Vercel Edge CDN (`/api/:path*` → Render).

---

## 1. End-to-End Frontend ↔ Backend Topology

```mermaid
flowchart LR
    U["User Browser (Mobile / Desktop)"] -->|"Static HTML / CSS / ES Modules"| V["Vercel Edge CDN (sin1)"]
    U -->|"fetch('/api/v1/*') + Bearer JWT + Cookies"| RW["Vercel Edge Rewrite (/api/:path*)"]
    RW -->|"HTTPS Proxy"| API["FastAPI Backend (Render)"]
    API -->|"Pooled SSL"| DB[("Neon PostgreSQL")]
```

- **Shared API Client (`frontend/js/api.js`):** All pages import `apiFetch`, token helpers (`getToken`, `refreshAccessToken`), role guards (`requireRolePage`), and the browser SHA-256 Proof-of-Work solver (`solvePowChallenge`).
- **Session Handling:** Access tokens (15-min HS256 JWT) are attached via `Authorization: Bearer <token>`, backed by an `HttpOnly; SameSite=Lax` refresh cookie (`envision_refresh`) for seamless silent refresh via `POST /api/v1/auth/refresh`.
- **Single-Origin Delivery:** Because `/api/:path*` is rewritten through Vercel on the same origin, browsers send cookies and JSON requests without CORS preflight overhead.

---

## 2. Role-Based User Workflows

### A. Onboarding & Authentication (`index.html` / `signup.html`)

```mermaid
sequenceDiagram
    actor User
    participant UI as index.html / signup.html
    participant JS as login.js / signup.js / api.js
    participant API as FastAPI (/api/v1/auth/*)

    User->>UI: Opens /signup or /
    JS->>API: GET /api/v1/auth/colleges (on signup)
    API-->>JS: Canonical college list
    User->>UI: Submits credentials (or full_name, email, phone, college)
    JS->>API: GET /api/v1/auth/challenge
    API-->>JS: Signed PoW challenge (prefix, difficulty, signature)
    JS->>JS: solvePowChallenge() via WebCrypto SHA-256
    JS->>API: POST /api/v1/auth/login or /register (payload + pow_nonce)
    API-->>JS: 200/201 { access_token, user } + Set-Cookie envision_refresh
    JS->>UI: Redirects by role -> /student, /volunteer, or /admin
```

- **Student Signup (`signup.js`):** Loads canonical colleges from `/api/v1/auth/colleges`, supports `"Other"` custom college entry, persists optional `phone`, solves the PoW (or Cloudflare Turnstile) challenge, and handles OTP verification when `REQUIRE_OTP_ON_REGISTER=true`.
- **Login (`login.js`):** Solves PoW/Turnstile, submits email/password (plus optional Admin TOTP code if 2FA is enrolled), stores the JWT, and routes to `/student`, `/volunteer`, or `/admin`.

---

### B. Student QR Pass Workflow (`student.html` + `student.js` + `qr.js`)

```mermaid
sequenceDiagram
    actor Student
    participant UI as student.html / student.js
    participant QR as qr.js (SVG Renderer)
    participant API as FastAPI (/api/v1/students/*)

    Student->>UI: Opens /student (requireRolePage("student"))
    UI->>API: GET /api/v1/students/me/qr (Bearer JWT)
    API-->>UI: { student_name, college_name, qr_token: "env2...", refresh_after_s: 30 }
    UI->>QR: Renders ISO/IEC 18004 SVG QR code
    UI->>API: GET /api/v1/students/me/participation
    API-->>UI: Personal participation history & earned points
    loop Every refresh_after_s (30s) while tab is visible
        UI->>API: GET /api/v1/students/me/qr
        API-->>UI: Fresh rotating env2. token
        UI->>QR: Updates QR pass automatically
    end
```

- **Rotating QR Security:** The QR payload (`env2.<student_id>.<bucket>.<nonce>.<sig>`) rotates automatically before expiry so screenshots cannot be reused at another booth.
- **PNG Export:** Students can also export their current pass card as a PNG directly in the browser.

---

### C. Volunteer Scanning & Scoring Workflow (`volunteer.html` + `volunteer.js`)

```mermaid
sequenceDiagram
    actor Volunteer
    participant UI as volunteer.html / volunteer.js
    participant API as FastAPI (/api/v1/*)

    Volunteer->>UI: Opens /volunteer (requireRolePage("volunteer"))
    UI->>API: GET /api/v1/volunteer/games
    API-->>UI: Assigned games list
    Volunteer->>UI: Scans QR via Camera (BarcodeDetector / vendored jsQR) or photo upload
    UI->>API: POST /api/v1/qr/verify { qr_token, game_id }
    API-->>UI: { valid: true, eligible: true, student_name, college_name }
    Volunteer->>UI: Selects Participant (+5) or Winner (+10) & clicks Submit
    UI->>API: POST /api/v1/participation { qr_token, game_id, result, idempotency_key }
    API-->>UI: 200 OK { points_awarded, college_name, result }
```

- **Offline-Safe Scanner:** Uses native `BarcodeDetector` when available, with a locally vendored `jsQR` fallback (`/static/vendor/jsqr.min.js`) and native file-input camera fallback for iOS/Android compatibility.
- **Double-Tap Safety:** Every submission generates a unique `idempotency_key` so retrying on flaky mobile networks never double-awards points.
- **Server-Authoritative Scoring:** The browser never sends `college_id` or `points`; both are resolved authoritatively on the backend.

---

### D. Admin Control Plane Workflow (`admin.html` + `admin.js`)

```mermaid
flowchart TD
    A["/admin (requireRolePage('admin'))"] --> H["Home Tab<br/>Live College Standings & KPIs"]
    A --> C["Colleges Tab<br/>GET /api/v1/admin/colleges (uncached) + Create/Approve/Merge"]
    A --> V["Volunteers Tab<br/>Create Volunteer & Assign Games"]
    A --> G["Games Tab<br/>Create/Manage Games & Point Values"]
    A --> R["Reset Tab<br/>Backup Download, TOTP 2FA, Audit Mode Freeze, Scoped Reset"]
```

- **Uncached College Management:** Admin dropdowns query `/api/v1/admin/colleges` (bypassing public cache) so newly created or merged colleges appear immediately.
- **Live Sync & Polling Guards:** Uses `serverless_polling` guards and `pagehide`/visibility lifecycle listeners so background refreshes stop cleanly when the tab is hidden or closed and never disrupt active form input.
- **Audit Mode & Scoped Reset:** Toggling Audit Mode freezes non-admin writes (`423 AUDIT_MODE_ACTIVE`), while scoped resets require Admin password, RFC 6238 TOTP code, and explicit confirmation phrase.

---

## 3. Frontend–Backend Endpoint Map

| Frontend Module | Backend Endpoints Consumed |
| --- | --- |
| `api.js` | `/api/v1/auth/challenge`, `/api/v1/auth/refresh`, `/api/v1/auth/logout`, `/api/v1/auth/me` |
| `login.js` | `POST /api/v1/auth/login` |
| `signup.js` | `GET /api/v1/auth/colleges`, `POST /api/v1/auth/request-otp`, `POST /api/v1/auth/register` |
| `student.js` | `GET /api/v1/students/me`, `GET /api/v1/students/me/qr`, `GET /api/v1/students/me/participation` |
| `volunteer.js` | `GET /api/v1/volunteer/games`, `POST /api/v1/qr/verify`, `POST /api/v1/participation` |
| `admin.js` | `/api/v1/admin/dashboard`, `/api/v1/admin/colleges`, `/api/v1/admin/games`, `/api/v1/admin/users`, `/api/v1/admin/audit-logs`, `/api/v1/admin/system/audit-mode`, `/api/v1/admin/reset/*` |
