# Envision --- Research Notes

**Project:** Envision\
**Research status:** Work completed and decisions recorded up to 10
December 2026\
**Purpose:** Document the research, requirements, technical
considerations, and decisions established so far.

> **Scope note:** This document separates confirmed project requirements
> and research already discussed from technical approaches that are
> still proposals. A proposed technology or technique should not be
> treated as implemented or experimentally validated.

------------------------------------------------------------------------

## 1. Project overview

Envision is a QR-based inter-college event management and scoring
system. It is intended to support an event involving approximately
**3--4 colleges**, around **4 societies**, and potentially **up to 2,000
students**.

The system is designed around a college-versus-college competition.
Students participate in games or activities, volunteers verify
participants using QR passes, and the system records points for each
college.

The main outcome is to determine and announce the winning college based
on the points accumulated by its students.

## 2. Problem being addressed

A multi-college event needs a reliable way to:

-   Register students and associate each student with their college.
-   Give each registered student a QR-based pass.
-   Let event volunteers verify a participant quickly at a game or
    activity.
-   Record participation and winner points consistently.
-   Aggregate student points into college totals.
-   Give administrators a way to monitor scores and determine the
    winning college.
-   Avoid exposing individual student rankings as a public competition.

The system should reduce manual score tracking and make the event's
scoring process easier to manage.

## 3. Confirmed requirements and decisions

### 3.1 Participants and scale

-   Expected participation: approximately 3--4 colleges.
-   Expected societies: approximately 4.
-   Potential student count: up to around 2,000.
-   Students register and receive a QR pass.
-   The QR pass is intended to be used for event/game verification.

These are planning estimates, not measured production capacity.

### 3.2 Roles

**Student** - Registers or signs in. - Accesses their own QR pass. - Can
see their own game result and points. - Cannot see other students'
scores or a public student leaderboard.

**Volunteer** - Uses a scanning interface to scan a student's QR pass. -
Identifies/verifies the participant. - Records the game result and
awards the applicable points.

**Admin** - Manages event data, games, participants, and scoring. -
Views college-level totals and leaderboard information. - Determines and
announces the winning college.

### 3.3 Scoring rules discussed

-   Winner of a game: **10 points**.
-   Other participating students: **5 participation points**.
-   Points earned by students contribute to their college's total.

The exact handling of ties, score corrections, duplicate scans,
cancelled games, and disputes still needs to be specified.

### 3.4 Visibility and leaderboard rules

A key product decision is that Envision is a **college-versus-college
competition**, not a public individual-student ranking system.

-   Students should see only their own game result and points.
-   Students should not see which individual student is at the top.
-   Public student rankings and public student leaderboards are not
    required.
-   College totals and the college leaderboard are for administrators.
-   The winning college will be announced.

This distinction should be enforced in both the frontend and backend API
authorization.

## 4. Main system flow researched

1.  A student registers and provides the required college information.
2.  The system creates the student's account/record.
3.  The student receives a QR pass associated with their account.
4.  At a game, a volunteer scans the QR pass.
5.  The backend verifies the QR/pass and participant record.
6.  The volunteer records the game outcome.
7.  The backend applies the relevant score: 10 points for the winner or
    5 participation points for another participant.
8.  The score is saved in the database.
9.  College totals are calculated or refreshed from the recorded scores.
10. Administrators monitor college totals and announce the winning
    college.
11. Students can view only their own results and points.

**Important:** This is the intended workflow. The full flow, including
duplicate-scan protection and transactional score recording, still
requires implementation and testing.

## 5. Technical research and considerations

### 5.1 Proposed technology stack

The following deployment architecture was researched/discussed as a
low-cost starting point:

  -----------------------------------------------------------------------
  Layer                   Proposed technology     Intended purpose
  ----------------------- ----------------------- -----------------------
  Frontend hosting        Cloudflare Pages        Host the web frontend

  Backend hosting         Render                  Deploy the FastAPI
                                                  application

  Database                Neon PostgreSQL         Store users, colleges,
                                                  games, and scores

  Cache (optional)        Upstash Redis           Cache frequently
                                                  requested data, such as
                                                  college totals

  DNS/CDN                 Cloudflare              DNS and edge delivery

  Source control          GitHub                  Store and manage
                                                  project code
  -----------------------------------------------------------------------

These are proposed choices, not a statement that the complete production
deployment is already running.

### 5.2 Hosting limitations considered

The free hosting options were considered with their limitations in mind:

-   Render free services may sleep when inactive, which can cause a
    delay on the first request.
-   Free-tier memory and compute resources are limited.
-   Free plans may not provide the scaling characteristics needed for
    sustained high traffic.
-   Neon and Upstash free plans have usage quotas and resource limits.

The project should therefore be load-tested on the actual deployment
configuration rather than assuming that a free-tier provider can handle
2,000 users simultaneously.

## 6. Scalability and traffic-management research

The expected event size makes traffic planning important. The number of
registered students is not the same as the number of simultaneous
requests. The system should estimate peak activity---for example, how
many volunteers may scan at the same time and how many students may open
their passes or results together.

The following areas have been identified for research and design.

### 6.1 Concurrent requests

A concurrent request is a request being processed while other requests
are also being handled.

Potential traffic spikes include: - Many students opening their QR
passes at the start of an event. - Multiple volunteers scanning
participants at the same time. - Several volunteers submitting scores
around the same time. - Students refreshing their result pages after
games.

The backend, database connection pool, and hosting plan all affect how
well the application handles this activity.

### 6.2 Rate limiting

Rate limiting restricts how frequently a client can make requests during
a defined time window.

Potential uses: - Prevent repeated login attempts. - Reduce abusive or
accidental repeated QR-validation requests. - Limit excessive API calls
from a single client or IP address.

Rate limiting should not be used as a replacement for authorization or
duplicate-score protection. Limits must be chosen based on normal
volunteer scanning speed and actual event traffic so legitimate users
are not blocked.

### 6.3 FastAPI async and blocking operations

FastAPI supports asynchronous request handlers, but using `async def`
does not automatically make every operation non-blocking.

Research topics identified: - Difference between synchronous and
asynchronous functions. - How blocking database or file operations
affect request handling. - When to use asynchronous database access. -
How to avoid blocking the event loop. - How to configure workers and
database connections for the deployment environment.

The implementation should be based on the libraries actually used by the
project.

### 6.4 PostgreSQL transactions and score integrity

Score submission is a critical operation because incorrect or duplicated
points can change the winning college.

The backend should use database transactions so related operations
succeed or fail together. For example, recording a game result and
applying its points should not leave the database in a partially updated
state.

Further design and testing are required for: - Preventing duplicate
score submissions. - Handling two volunteers submitting results for the
same participant/game. - Ensuring a score is awarded only to an
authorized participant. - Maintaining a consistent college total. -
Supporting authorized score corrections with an audit trail.

PostgreSQL should remain the authoritative source for score records.

### 6.5 Redis caching

Redis was considered as an optional cache for frequently requested or
calculated information, such as college totals.

Important design principle: - PostgreSQL remains the source of truth for
participants and scores. - Redis may hold temporary/cached leaderboard
or college-total data. - QR validation and score authority should not
depend solely on cached data. - Cache invalidation or refresh behaviour
must be designed so administrators do not see misleading totals.

Redis is a potential optimization, not a substitute for correct database
design.

### 6.6 Database connections and bottlenecks

The database can become a bottleneck if the application opens too many
connections or performs inefficient queries.

Topics identified for further work: - SQLAlchemy connection pooling. -
Appropriate pool size for the hosting plan. - Query efficiency and
indexes. - Avoiding unnecessary repeated aggregate queries. - Monitoring
database connection usage and query latency.

### 6.7 Load balancing and queues

Load balancing and background queues were identified as concepts to
understand for larger-scale systems.

They are not confirmed requirements for the initial event deployment.
Their necessity should be decided after measuring the workload and
identifying actual bottlenecks. For the expected initial scale, a
simpler architecture may be sufficient if it is configured and tested
properly.

## 7. QR scanning: performance and reliability

QR scanning is a central interaction in Envision. The scanning
experience must be quick enough for volunteers to process participants
without creating queues.

The following areas need to be investigated and tested:

-   Camera initialization time and permission handling.
-   QR detection speed in different lighting conditions.
-   Whether the scanner repeatedly processes the same QR while it
    remains in view.
-   Network latency between scan and backend response.
-   Loading, success, invalid-QR, and duplicate-scan feedback.
-   Behaviour when the internet connection is slow or unavailable.
-   Safe handling of repeated submissions.

A useful performance measurement is the time from the QR becoming
visible to the volunteer receiving a clear verification result. This
should be measured on the actual devices and network expected at the
event.

## 8. Security and data integrity considerations

The following are necessary design considerations:

-   Authenticate students, volunteers, and administrators.
-   Enforce role-based authorization on the backend, not only by hiding
    frontend pages.
-   Ensure students can access only their own results.
-   Ensure volunteers can perform only the operations permitted to their
    role.
-   Restrict college leaderboard and administrative data to authorized
    admins.
-   Validate QR tokens on the backend.
-   Prevent a QR scan from automatically granting points without a valid
    game/result operation.
-   Protect score submission against duplicate requests and concurrent
    updates.
-   Keep a record of who awarded or corrected a score.

The exact QR token format, expiry policy, authentication mechanism, and
audit-log schema still need to be finalized.

## 9. Non-functional requirements identified

  -----------------------------------------------------------------------
  Requirement                         Why it matters
  ----------------------------------- -----------------------------------
  Performance                         QR verification and score
                                      submission should respond quickly.

  Scalability                         The system should handle event-time
                                      traffic spikes.

  Reliability                         A temporary failure should not
                                      silently lose a score.

  Data integrity                      Points must not be duplicated or
                                      incorrectly assigned.

  Security                            Students and volunteers must not
                                      access admin-only data or actions.

  Usability                           Volunteers need a simple, clear
                                      scanning interface.

  Maintainability                     The codebase should be
                                      understandable and easy to debug.

  Observability                       Errors, latency, and failed
                                      requests should be measurable.
  -----------------------------------------------------------------------

These are identified quality goals. Numeric service-level targets have
not yet been established.

## 10. Research status

### Established so far

-   [x] Defined Envision as a QR-based inter-college event system.
-   [x] Recorded the expected planning scale: 3--4 colleges, around 4
    societies, and up to approximately 2,000 students.
-   [x] Defined the student, volunteer, and admin roles.
-   [x] Established the college-versus-college competition model.
-   [x] Established that students see only their own results and points.
-   [x] Established that individual student rankings are not public.
-   [x] Established that college totals/leaderboard are admin-facing and
    the winning college is announced.
-   [x] Discussed the 10-point winner and 5-point participation scoring
    rules.
-   [x] Mapped the intended
    registration-to-QR-scan-to-score-to-college-total flow.
-   [x] Compared a proposed low-cost hosting architecture using
    Cloudflare Pages, Render, Neon PostgreSQL, and optional Upstash
    Redis.
-   [x] Identified hosting free-tier limitations that need to be
    considered.
-   [x] Identified scalability topics: concurrency, rate limiting,
    FastAPI async behaviour, database transactions, connection pooling,
    Redis caching, load balancing, queues, and load testing.
-   [x] Identified QR scanning speed and duplicate processing as
    important user-experience and integrity concerns.

### Still to research, specify, or validate

-   [ ] Define exact database entities, relationships, constraints, and
    indexes.
-   [ ] Finalize authentication, role permissions, and QR token design.
-   [ ] Specify duplicate-scan and duplicate-score prevention.
-   [ ] Define tie handling, score corrections, disputes, and game
    cancellation rules.
-   [ ] Set measurable response-time and availability targets.
-   [ ] Estimate peak requests per second from the actual event schedule
    and volunteer count.
-   [ ] Configure and test database connection pooling.
-   [ ] Decide whether Redis is necessary for the first release.
-   [ ] Run load tests and record throughput, latency, error rate, and
    resource usage.
-   [ ] Test QR scanning on the devices and network that will be used at
    the event.
-   [ ] Test failure scenarios, including slow internet, backend
    downtime, and repeated submissions.
-   [ ] Verify that students cannot access other students' results or
    admin-only college totals.
-   [ ] Confirm the final hosting plan and its limits before the event.

## 11. Current conclusion

Envision's core workflow and product rules have been established. The
most important technical risks are reliable QR verification, fast
volunteer scanning, correct score recording under concurrent requests,
and protecting role-specific data.

The proposed architecture is a practical starting point for
investigation, but its ability to support the event has not yet been
demonstrated through load testing. The next phase should turn the
identified concerns into concrete database constraints, API behaviour,
security rules, and measurable performance tests.

------------------------------------------------------------------------

*Last updated: 10 December 2026*
