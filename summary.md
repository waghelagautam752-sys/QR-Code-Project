# Envision Arena 2027 — Project Summary & Workflow Guide

> A beginner-friendly guide to what this project does, how every part works together, and how you can explain it to anyone in under a minute.

---

## 1. What is this project? (The Simple Explanation)

**Envision Arena 2027** is a **QR-code based college competition website**.

Instead of using paper slips or Excel sheets to track who played which game at a college fest, everything happens digitally on phones:

- **Students** register online and get a **personal digital QR pass** on their phone.
- **Volunteers** run each game stall (for example, *Chess*, *BGMI*, *Quiz Bowl*). They **scan the student's QR pass** and award points.
- **Points go straight to the student's college** — not just the student — so colleges compete against each other on a **live leaderboard**.
- **Admins** control the whole event: add colleges, create games, create volunteer logins, monitor live college scores, and reset data when needed.

**Live Website:** https://qr-code-project-sable.vercel.app/

---

## 2. How to Explain This Project in 60 Seconds

If someone asks *"What did you build?"*, you can say:

> *"We built a web app for college fest competitions called **Envision Arena 2027**. Students sign up and get a **single, permanent, unique QR code** on their phone that they can download and reuse for every game. Volunteers at each game stall scan the student's QR code using their phone camera and tap either **Participant (+5 points)** or **Winner (+10 points)**. Those points are saved in a cloud database and instantly added to the student's college total on the **Admin live leaderboard**. The whole thing is mobile-friendly, hosted on Vercel with a Neon PostgreSQL database, and secured so duplicate scans and fake logins are blocked."*

---

## 3. Who Uses It? (The 3 Roles)

There are **3 types of users**, each with their own separate screen:

| Role | Where they log in | What they can do |
|------|-------------------|------------------|
| **Student** | `/signup` (register) & `/` (login) | View their **Participant QR Code**, download it as a PNG, view their profile, and check which games they played. |
| **Volunteer** | `/` (login using ID & password given by Admin) | Pick their assigned game stall, scan a student's QR code (live camera or photo), verify eligibility, and award **+5 (Participant)** or **+10 (Winner)** points. |
| **Admin** | `/` (login) | See the **live college leaderboard & graph**, add **colleges**, create **volunteer accounts** and assign them to games, add/edit/delete **games**, read the plain-English **Admin Activity Log**, and **reset** competition data. |

---

## 4. The Complete Step-by-Step Workflow

```mermaid
flowchart TD
    A["1. Admin sets up the event"] --> B["Adds Colleges (e.g. TSDC)"]
    A --> C["Adds Games (e.g. Chess, BGMI)"]
    A --> D["Creates Volunteer login & assigns a game"]

    E["2. Student registers at /signup"] --> F["Picks College (or 'Other')"]
    F --> G["Gets single permanent unique QR Pass"]

    G --> H["3. Student visits a game stall & plays"]
    D --> I["Volunteer logs in at /"]
    H --> I
    I --> J["Volunteer scans Student's QR Pass"]

    J --> K{"Backend checks QR"}
    K -->|"Expired / Fake / Already played"| L["Blocked with clear error message"]
    K -->|"Valid & eligible"| M["Volunteer awards: Participant (+5) or Winner (+10)"]

    M --> N["4. Points saved to Neon Database"]
    N --> O["5. Student's College score updates live on Admin Dashboard"]
```

### Real-life example (follow one student)

1. **Setup (Admin):**
   - Admin logs in at `/` and opens **Menu → Add College** → adds **TSDC**.
   - Opens **Menu → Add Games** → adds **Chess**.
   - Opens **Menu → Add Volunteer** → creates a volunteer login (email + password) and assigns them to **Chess**.
   - Admin shares that email and password with the Chess volunteer.

2. **Registration (Student):**
   - A student opens `/signup` on their phone.
   - Enters Name, Email, Password (min 8 chars), and picks **TSDC** from the College dropdown *(or chooses **"Other (Volunteer / Guest)"** if they aren't tied to a listed college)*.
   - Immediately lands on `/student` and sees their **Participant QR Code**.
   - *(The raw QR code text is hidden cleanly on the screen, and the QR pass **never changes** — it is unique to that student and can be downloaded as a PNG to use at every game stall.)*

3. **Playing & Scoring (Volunteer):**
   - The student walks up to the **Chess** stall and shows their phone screen.
   - The volunteer logs in at `/`, chooses **Chess**, and taps **Start Camera Scan** *(or **Scan Photo / Camera**)*.
   - The server checks:
     - Is this a real, unexpired QR pass?
     - Is this volunteer allowed to score **Chess**?
     - Has this student already been scored for **Chess**?
   - If everything checks out, the student's name and college appear on screen.
   - The volunteer picks **Participant (+5 pts)** or **Winner (+10 pts)** and taps **Confirm & Submit Points**.

4. **Live Results (Admin):**
   - **TSDC** immediately gains **+5** or **+10** points.
   - The **Admin → Home** dashboard updates the college totals, rankings, and bar graph automatically.

---

## 5. How Every Page Works

| Page / URL | Purpose |
|------------|---------|
| `/` | **Home & Login** — Envision Arena 2027 branding, centered login card, and quick-fill demo buttons (Student, Volunteer, Admin). |
| `/signup` | **Student Registration** — Simple form with Name, Email, Password, and College dropdown (includes `"Other (Volunteer / Guest)"`). No OTP required right now. |
| `/student` | **Student Portal** — Clean **Participant QR Code** (permanent, unique per student, downloadable as PNG), **Profile**, and **History** in the Menu drawer. |
| `/volunteer` | **Volunteer Portal** — Assigned game selector, live camera scanner + photo upload fallback (`jsQR`), verification card, and **+5 / +10** scoring form. *(Scan history table is removed so the page stays fast on phones.)* |
| `/admin` | **Admin Portal** — 5 simple menu tabs: **Home** (college graph & rankings), **Add College**, **Add Volunteer** (+ plain-English Activity Log), **Add Games**, and **Reset**. |
| `/api/health` | **Health Check** — Shows whether the backend server and Neon database are online (`"status": "ok"`). |

---

## 6. Why It's Safe & Cheat-Proof (In Everyday Words)

You don't need to be a security expert to explain these:

1. **Unique Permanent QR Code Per Student:**
   Every student receives **one unique QR code** (backed by a database `UNIQUE` constraint on `users.static_qr_code`). It never repeats for another student, never changes on refresh, and can be downloaded as a PNG pass and scanned reliably at every game stall.
2. **One Score Per Student Per Game (No Double-Counting):**
   The database blocks scoring the same student twice for the same game. Even if a volunteer taps "Submit" twice by accident on slow Wi-Fi, an **idempotency key** ensures points are only counted **once**.
3. **Locked-Down Scoring Rules:**
   Volunteers can **only** submit **+5 (Participant)** or **+10 (Winner)** — the backend enforces the exact numbers, not the browser.
4. **Bot Protection on Login & Signup:**
   When someone logs in or registers, the browser quietly solves a tiny math puzzle (**Proof-of-Work challenge**) before sending the password. Normal users never notice it, but automated bots get slowed down.
5. **Encrypted Passwords:**
   Passwords are stored as scrambled **Argon2** hashes — even someone looking directly at the database cannot read anyone's password.
6. **Immutable Audit Logs:**
   Important actions are permanently recorded in the database so history can't be silently tampered with.

---

## 7. Tech Stack (Explained Simply)

Think of the app like a **restaurant**:

| Part | Technology | Simple Analogy |
|------|------------|----------------|
| **Frontend** (what you see) | HTML, CSS, JavaScript (`frontend/` → built into `public/`) | The **dining room & menu** the customer touches. |
| **Backend** (the brains & rules) | Python + **FastAPI** (`backend/`) | The **kitchen** that checks orders, enforces rules, and prepares results. |
| **Database** (where data lives) | **Neon PostgreSQL** (cloud) / SQLite (local testing) | The **ledger book** where every college, game, user, and score is safely saved. |
| **Hosting** (puts it on the internet) | **Vercel** (`vercel.json`) | The **building** that hosts both the frontend and backend on one URL. |
| **QR Libraries** | `qrcode-generator` (create QR) & `jsQR` (read QR) | The **ticket printer** and **barcode scanner**. |
| **Build Script** | `scripts/sync-public.mjs` (zero-dependency Node.js) | Copies frontend files into `public/` with cache-busting `?v=` tags when deploying. |

---

## 8. Folder Map (What Lives Where)

```text
envision-dev/
├── frontend/          # Source pages (HTML, CSS, JS) that you edit
│   ├── index.html     # Login & Home page
│   ├── signup.html    # Student Registration
│   ├── student.html   # Student QR Pass portal
│   ├── volunteer.html # Volunteer Scanner & Scoring portal
│   ├── admin.html     # Admin Dashboard (5 tabs)
│   ├── css/           # Styling (theme-override.css, vip-pass.css, etc.)
│   ├── js/            # Logic for each page (api.js, login.js, student.js, etc.)
│   └── vendor/        # Local copy of jsQR scanner library
├── public/            # Auto-generated copy served by Vercel (from sync-public.mjs)
├── backend/           # Python FastAPI server (routes, auth, QR checks, scoring)
│   └── app/
│       ├── main.py    # App entry point & page routes
│       ├── config.py  # Environment settings & secrets check
│       ├── db.py      # PostgreSQL / SQLite connection helper
│       ├── seed.py    # Creates demo accounts (Admin, Volunteer, Student)
│       ├── routers/   # API endpoints (auth, students, volunteers, admin)
│       └── services/  # Core business rules (QR verification, scoring, audit)
├── database/
│   └── schema.sql     # Database tables & safety constraints
├── scripts/
│   └── sync-public.mjs # Builds public/ from frontend/ before Vercel deploy
├── vercel.json        # Vercel hosting, routing & security header config
└── summary.md         # This guide
```

---

## 9. How It Is Deployed (Live Setup)

1. **Code** lives on GitHub: `https://github.com/waghelagautam752-sys/QR-Code-Project.git` (branch: `main`).
2. **Database** lives on **Neon PostgreSQL** (initialized using `database/schema.sql`).
3. **Vercel** connects to GitHub `main`:
   - Every time new code is pushed to `main`, Vercel automatically runs `npm run build:public` and deploys both the frontend and FastAPI backend together on **one link**.
4. **Required Environment Variables in Vercel** *(never stored in GitHub)*:
   - `DATABASE_URL` — Neon pooled PostgreSQL connection string
   - `JWT_SECRET` — Random 32+ character secret for login tokens
   - `QR_HMAC_SECRET` — Separate random 32+ character secret for signing QR passes
   - `ENVIRONMENT` — `prod`

---

## 10. Quick Demo Accounts (For Testing)

Currently active demo accounts on the live database *(password for all: `Envision@2026`)*:

| Role | Email |
|------|-------|
| **Admin** | `admin@envision.edu` *(display name: Gautam)* |
| **Volunteer** | `volunteer1@envision.edu` |
| **Student** | `aarav@ait.edu` |

*(You can also click the **Student**, **Volunteer**, or **Admin** quick-fill buttons on the login card.)*
