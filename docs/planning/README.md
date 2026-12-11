# Planning & Architecture Documents

This folder contains the planning, specification and scale documents for the QR event-management platform. They describe the product as designed for an 800-attendee event, with structural foundations for 100K+ later.

| # | Document | What it answers |
|---|---|---|
| 01 | `01_Research_Blueprint.pdf` | Why this design, what research said, costs and risks |
| 02 | `02_PRD.pdf` | What we build, for whom, with acceptance criteria |
| 03 | `03_Specs_Sheet.xlsx` | Requirements, API contract, data model, security cases, test plan, capacity, scale register |
| 04 | `04_System_Flow.pdf` | Every workflow, decision tree and failure branch |
| 05 | `05_System_Design.pdf` | Architecture, schema invariants, QR design, auth, check-in transaction, threat model |
| 06 | `06_Infrastructure_Load.pdf` | 800-person traffic model, capacity math, load-test plan, growth path |
| 07 | `07_Troubleshooting_Runbook.pdf` | Event-day incident playbook |
| 08 | `08_Paid_Services.pdf` | What needs money (baseline: none) and what does not |
| 09 | `09_800_Person_Event_Plan.pdf` | Readiness timeline, staffing, drills, day-of operations |
| 10 | `10_Scale_Foundation.pdf` | What is kept now so 100K later is a deployment change, not a rewrite |
| — | `research.md` | Raw research notes and open questions |

## Key facts

- **Current scale:** 800 attendees, ~10 booths, ~30 volunteers.
- **Traffic budget:** 50 req/s sustained, 200 req/s burst, p95 API < 300 ms.
- **Required software cost:** ₹0; optional domain and a $7 event-week instance.
- **Future posture:** stateless API, event-scoped schema keys, cursor pagination, idempotency, outbox and cache/queue seams. Kubernetes, Kafka, sharding and microservices are deliberately deferred until measured triggers fire.

## Status

Research and planning are complete. Implementation, load testing and event drills are pending. Capacity numbers are planning estimates until measured; anything untested is labelled as such in the specs workbook.
