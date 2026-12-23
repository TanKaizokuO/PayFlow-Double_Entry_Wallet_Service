# PayFlow — Double-Entry Wallet Ledger with Built-In Rate Limiting

**Purpose:** a single backend portfolio project that proves correctness under concurrency, not feature count.

The v1 spec described a wallet service with a mutable balance, locking, and a set of production-hygiene features. v2 keeps that surface but changes the core: **balances are derived from an append-only double-entry ledger, and the system can prove its own correctness via reconciliation.** Everything else in this document exists to support or demonstrate that claim.

Domain fit: closest to what Razorpay / CRED-style fintech companies actually build. Also feeds Distributed Systems coursework directly (outbox pattern, isolation levels, deterministic lock ordering).

---

## 0. What This Project Is Meant To Prove

A reviewer skimming the repo for 90 seconds should come away with:

1. This person understands that money movement is a **ledger problem**, not a CRUD problem.
2. This person can **prove** concurrency correctness, not just claim it (tests + reconciliation job).
3. This person ships **production hygiene** by default (migrations, CI, metrics, structured logs, health checks).
4. This person **measures** things (before/after numbers in the README, not adjectives).

Any feature that doesn't serve one of those four is a candidate for the cut list in §12.

---

## 1. Tech Stack

| Layer                | Choice                                                 | Notes                                                            |
| -------------------- | ------------------------------------------------------ | ---------------------------------------------------------------- |
| API                  | FastAPI (async)                                        |                                                                  |
| DB                   | PostgreSQL 16                                          | SQLAlchemy 2.0 — Core for money-movement queries, ORM elsewhere  |
| Migrations           | Alembic                                                | with a drift check in CI (§8.1)                                  |
| Cache / rate limiter | Redis 7                                                | Lua scripts for atomic bucket ops                                |
| Validation           | Pydantic v2                                            |                                                                  |
| Auth                 | JWT access + refresh, Argon2 password hashing          | role + user_id claims                                            |
| Testing              | pytest, pytest-asyncio, testcontainers, Hypothesis     |                                                                  |
| Load testing         | k6 or Locust                                           |                                                                  |
| Metrics              | prometheus-client                                      | `/metrics` endpoint                                              |
| Containers           | Docker + docker-compose (api, postgres, redis, worker) |                                                                  |
| CI                   | GitHub Actions                                         | lint (ruff) → type-check (mypy) → migration drift → test → build |
| Logging              | structlog, JSON output                                 | request_id, user_id, route, latency_ms, status                   |

---

## 2. Core Domain Model

### 2.1 Money representation — decide this first

**All monetary amounts are `BIGINT` in minor units** (paise, cents). Never float, never `Decimal` at the storage layer. A `Money` value object in `core/` wraps `(amount_minor: int, currency: str)` and is the only type allowed to cross service boundaries.

Rationale to state in the README: floats lose pennies, and integer minor units make the "sum of ledger entries == 0" invariant exact rather than approximate.

### 2.2 Entities

| Entity            | Purpose                                                                                                                                                |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `User`            | account holder; `role` ∈ {admin, support, customer}; Argon2 password hash                                                                              |
| `Wallet`          | one per user per currency; `balance_minor` is a **cached projection**, not the source of truth; `version` for optimistic concurrency on the projection |
| `Transaction`     | a logical money movement; carries state machine (§3.2); immutable except `status`                                                                      |
| `LedgerEntry`     | **append-only**; the actual source of truth. Every `Transaction` produces ≥2 entries summing to zero                                                   |
| `IdempotencyKey`  | `(user_id, key)` unique; stores request hash, status, response body, status code, expiry                                                               |
| `AuditLog`        | append-only, hash-chained (§3.4); who / what / when / before / after                                                                                   |
| `OutboxEvent`     | written in the same transaction as the state change; published by a worker (§3.5)                                                                      |
| `RateLimitMetric` | Postgres table holding **flushed aggregates** only. Live buckets live in Redis — this is deliberately not called `RateLimitBucket`                     |

### 2.3 Database-level invariants

These are constraints, not application checks. Enforcing them below the app layer is the point.

```sql
-- balances can never go negative
ALTER TABLE wallets ADD CONSTRAINT wallet_balance_non_negative
  CHECK (balance_minor >= 0);

-- idempotency keys are scoped per user, not global
ALTER TABLE idempotency_keys ADD CONSTRAINT idem_key_unique_per_user
  UNIQUE (user_id, key);

-- ledger entries are immutable and append-only
REVOKE UPDATE, DELETE ON ledger_entries FROM payflow_app;
REVOKE UPDATE, DELETE ON audit_logs    FROM payflow_app;

-- a transaction's entries must balance (enforced by a deferred constraint trigger)
-- SUM(amount_minor) OVER (PARTITION BY transaction_id) = 0
```

The revoked-permission approach requires two DB roles: `payflow_migrator` (owns schema, used by Alembic) and `payflow_app` (runtime, restricted). Set this up in the compose file and document it — it's a detail almost no portfolio project has.

---

## 3. Core Features

### 3.1 Double-Entry Ledger (the centerpiece)

Every money movement writes **two or more `LedgerEntry` rows in a single transaction, summing to zero.**

A transfer of ₹500 from wallet A to wallet B:

```
LedgerEntry(txn_id=T, wallet_id=A, amount_minor=-50000, currency=INR)
LedgerEntry(txn_id=T, wallet_id=B, amount_minor=+50000, currency=INR)
```

A top-up debits a system account, so external money entering the system is still balanced:

```
LedgerEntry(txn_id=T, wallet_id=SYSTEM_FUNDING, amount_minor=-50000)
LedgerEntry(txn_id=T, wallet_id=A,              amount_minor=+50000)
```

`Wallet.balance_minor` is a cached projection updated in the same transaction. It exists for read performance only.

**Reconciliation** — `POST /v1/admin/reconcile` recomputes every wallet balance as `SUM(ledger_entries.amount_minor)` and asserts zero drift against the cached projection. It:

- runs as a scheduled job (nightly in compose, via the worker)
- runs in CI after the concurrency test suite
- returns a per-wallet drift report and fails loudly on any non-zero drift

This is the single most valuable artifact in the project. It turns "my system is correct" into a command a reviewer can run.

**Transfers must be same-currency.** Cross-currency is explicitly out of scope; enforce it with a check in the service and note it in the "what I'd do next" section.

### 3.2 Transaction State Machine

```
        ┌─────────┐
        │ pending │
        └────┬────┘
             │
      ┌──────┴──────┐
      ▼             ▼
 ┌────────┐    ┌────────┐
 │ posted │    │ failed │
 └───┬────┘    └────────┘
     │
     ▼
┌──────────┐
│ reversed │
└──────────┘
```

- Transitions are enforced in one place (`services/transaction_state.py`), never with scattered `if status ==` checks.
- **Reversals never mutate or delete rows.** A reversal creates a new `Transaction` with compensating `LedgerEntry` rows and links back via `reverses_transaction_id`. The original stays `posted`; its `reversed_by` field is set.
- This gives the `support` role something real to do (dispute resolution), which the v1 spec did not.
- Illegal transitions return `409 Conflict` with a machine-readable code, not `400`.

### 3.3 Idempotency (corrected — v1 had a race)

The v1 flow ("process normally, then store the key") allows two concurrent requests with the same key to both miss the lookup and both process. Corrected flow:

1. **Insert first.** `INSERT INTO idempotency_keys (user_id, key, request_hash, status='in_progress')` in its **own committed transaction**, before any business logic.
2. **Unique violation is the concurrency signal.** If the insert fails:
   - existing row `status='completed'` and `request_hash` matches → return the stored response verbatim (same status code, plus `Idempotent-Replay: true` header)
   - existing row `status='completed'` and hash differs → `422 Unprocessable Entity` (key reused with a different payload)
   - existing row `status='in_progress'` → `409 Conflict` with `Retry-After: 1` (a request with this key is in flight)
3. **Process** the business transaction.
4. **Complete.** Update the key row with `response_body`, `status_code`, `status='completed'`.

Additional requirements:

- Unique constraint is on **`(user_id, key)`**, not `key` alone. A global unique key lets one user probe or collide with another's keys.
- `expires_at` = created_at + 24h (Stripe convention). A worker job purges expired rows.
- **Crash recovery:** rows stuck `in_progress` past a `stale_after` threshold (say 60s) are swept to `failed` by the worker, freeing the key. Document this — "what happens if the process dies mid-request" is a guaranteed interview question.
- Required on every mutating endpoint via a FastAPI dependency; missing header → `400` with a clear error code.

### 3.4 Atomicity & Concurrency (decided, not optional)

**Choose pessimistic locking.** `SELECT ... FOR UPDATE` on the wallet rows. State the rationale in the README: contention on a hot wallet is high, and optimistic retry under high contention degrades into a retry storm. Optimistic (`version` column) is retained only for the balance projection where contention is low.

**Deterministic lock ordering — the detail that matters.** A two-wallet transfer must acquire locks sorted by `wallet_id`:

```python
first, second = sorted([from_wallet_id, to_wallet_id])
# SELECT ... FOR UPDATE in that order, always
```

Without this, concurrent A→B and B→A transfers deadlock. With it, one simply waits. Write the test that proves it (§7).

Also specify and document:

- **Isolation level:** `READ COMMITTED` (Postgres default), sufficient given explicit row locks.
- **Retry policy:** on `40001` (serialization failure) / `40P01` (deadlock detected), retry up to 3 times with jittered backoff. Log every retry with the transaction ID.
- **Lock timeout:** `SET LOCAL lock_timeout = '3s'` so a stuck lock returns an error rather than hanging the request.

### 3.5 Auditability — hash-chained

Every state-changing action inserts an `AuditLog` row **in the same DB transaction** as the change. If the audit write fails, the whole operation rolls back.

Upgrade over v1: each row stores

```
prev_hash  = hash of the previous row for this entity
hash       = sha256(prev_hash || actor_id || action || before || after || timestamp)
```

`GET /v1/admin/audit-logs/verify` walks the chain and reports the first broken link. Tampering becomes **detectable**, not merely prevented by permissions. Cheap to implement, and it demos well in a screenshot.

### 3.6 Transactional Outbox

State change + `OutboxEvent` row committed atomically; a background worker polls unsent events, publishes them, and marks them sent.

- This is the canonical answer to "how do you do reliable side effects without two-phase commit."
- The consumer can be minimal — a webhook sender, or a fake notification service that logs. One consumer is enough to demonstrate the pattern.
- Worker uses `SELECT ... FOR UPDATE SKIP LOCKED` so multiple worker replicas don't double-publish. Say so.
- Delivery is **at-least-once**; consumers must be idempotent. State this explicitly rather than pretending it's exactly-once.

### 3.7 Rate Limiter (self-built, not a library)

Implement **token bucket** and **sliding window log** yourself, backed by Redis.

Three things v1 omitted, and they're exactly the interview follow-ups:

**a) Atomicity.** Read-compute-write against Redis is a race. Implement the bucket as a **Redis Lua script** so check-and-decrement is a single atomic operation. Call this out in the README.

**b) Redis failure mode.** Decide and make it configurable: **fail-open by default** (availability over protection — a rate limiter outage shouldn't take down the API), with a `RATE_LIMIT_FAIL_MODE=closed` option. Log loudly when degraded, and expose it as a metric.

**c) Key design and cardinality.**

```
rl:{algo}:{scope}:{identifier}:{route}
e.g.  rl:tb:user:42:POST:/v1/transactions/transfer
```

Every key gets a TTL slightly longer than its window so keys self-expire. Never key on unbounded values.

Other requirements:

- Applied as FastAPI middleware, configurable per-route and per-role (customer: 60/min; support: 300/min; admin: unlimited).
- **Tighter limit on `/v1/auth/login`** specifically — 5/min per IP, and per-account lockout after repeated failures.
- Write-back: counters live in Redis on the hot path; the worker flushes aggregates to `RateLimitMetric` periodically for reporting. No DB write in the request path.
- `429` responses carry `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`.
- `GET /v1/admin/rate-limits` shows live bucket state (demo screenshot).

### 3.8 RBAC — role _and_ ownership

v1 checked role only, which leaves `GET /wallets/{id}` as an IDOR: a `customer` passing another customer's wallet ID passes the role check and reads the data.

The authorization dependency must check **both**:

```python
def require(role: Role, ownership: OwnershipRule | None = None): ...
```

- `customer` → own wallets and own transactions only
- `support` → read-only across all users; may initiate reversals; cannot move money directly
- `admin` → full access + rate-limit configuration + reconciliation

**Return `404`, not `403`, when a customer requests a resource they don't own.** `403` confirms the resource exists and leaks information. Test this explicitly.

Enforcement lives in one dependency in `core/authz.py`. No `if user.role ==` inside route handlers.

---

## 4. Observability

### 4.1 Metrics — `/metrics` (Prometheus format)

RED metrics:

- `http_requests_total{route, method, status}`
- `http_request_duration_seconds` (histogram, per route)
- `http_errors_total{route, code}`

Domain metrics — these are what make the dashboard interesting:

- `transfers_total{status}`
- `ledger_drift_minor` (gauge, set by reconciliation — should be pinned to 0)
- `idempotency_replays_total`
- `rate_limit_rejections_total{route, role}`
- `outbox_pending_events` (gauge)
- `db_lock_retries_total`

### 4.2 The measured optimization (required README section)

Ship **one** optimization with before/after numbers. Candidates: adding the right composite index, tuning the connection pool, batching audit writes, or replacing an N+1 in the transaction list endpoint.

A p99 that went from 340ms → 45ms with an explanation of _why_ is worth more to a reviewer than three additional features. Include the k6 output for both runs.

### 4.3 Logging

- structlog, JSON, one line per request: `request_id`, `user_id`, `route`, `method`, `status`, `latency_ms`.
- `request_id` from `X-Request-ID` header if present, else generated; propagated to the worker via the outbox row.
- **No PII in logs.** Implement a redaction processor and show it in the repo. Never log tokens, password fields, or full email addresses.

---

## 5. API Surface

All routes under `/v1/`.

```
POST   /v1/auth/register
POST   /v1/auth/login              → access + refresh (rate limited 5/min/IP)
POST   /v1/auth/refresh            → rotation + revocation list
POST   /v1/auth/logout

POST   /v1/wallets                 (idempotent)
GET    /v1/wallets/{id}            (role + ownership; 404 on non-owned)
GET    /v1/wallets/{id}/transactions   (keyset pagination)
POST   /v1/wallets/{id}/topup      (idempotent, atomic, audited)

POST   /v1/transactions/transfer   (idempotent, atomic, audited)
GET    /v1/transactions/{id}
POST   /v1/transactions/{id}/reverse   (support/admin; compensating entries)

GET    /v1/admin/audit-logs        (keyset pagination; admin/support)
GET    /v1/admin/audit-logs/verify (hash chain integrity)
POST   /v1/admin/reconcile         (drift report)
GET    /v1/admin/rate-limits       (live bucket state)

GET    /health                     (liveness — process is up)
GET    /ready                      (readiness — pings Postgres + Redis)
GET    /metrics                    (Prometheus)
```

### 5.1 Pagination

**Keyset (cursor) pagination, not offset**, on `/transactions` and `/audit-logs` — these are the tables that grow without bound. Cursor encodes `(created_at, id)`. Explain the choice in the README: offset pagination degrades linearly and skips/duplicates rows when data is inserted between pages.

### 5.2 Error envelope

RFC 7807 `application/problem+json` on every error, with a stable machine-readable code:

```json
{
  "type": "https://payflow.dev/errors/insufficient-funds",
  "title": "Insufficient funds",
  "status": 422,
  "code": "WALLET_INSUFFICIENT_FUNDS",
  "detail": "Wallet balance is 12000, requested 50000",
  "instance": "/v1/transactions/transfer",
  "request_id": "01HZ..."
}
```

One error catalogue in `core/errors.py`. Codes are part of the API contract and don't change.

---

## 6. Architecture

```
app/
  routers/       # HTTP only — parse, call service, serialize. No DB, no logic.
  services/      # business logic — ledger rules, state machine, idempotency, authz rules
  repositories/  # DB access only — SQLAlchemy queries. No business logic.
  models/        # SQLAlchemy models
  schemas/       # Pydantic request/response
  middleware/    # rate limiter, request-ID, logging, metrics
  workers/       # outbox publisher, reconciliation, idempotency sweeper, metric flusher
  core/          # config, security, authz, errors, money, db session
tests/
  unit/          # service layer, pure logic
  integration/   # real Postgres + Redis via testcontainers
  concurrency/   # the money-conservation suite (§7)
  property/      # Hypothesis invariants
```

Rules enforced by review (and by an import-linter check in CI, if time allows):

- Routers never import `models/` or touch a session.
- Services never import SQLAlchemy models — they go through repositories.
- Only `core/money.py` constructs `Money`.

---

## 7. Test Strategy — the correctness proof

This section is the portfolio artifact. Prioritize it over features.

### 7.1 The money-conservation suite (must have)

Not a single concurrent-transfer test. Run **100 concurrent transfers in a ring across 10 wallets** and assert:

1. `SUM(all ledger entries) == 0` — money is conserved
2. No wallet balance ever went negative
3. Every `Wallet.balance_minor` equals `SUM(its ledger entries)` — projection matches truth
4. Every completed transaction has ≥2 entries summing to zero

Then run the same load with **bidirectional transfers between the same pair** (A→B and B→A simultaneously) to exercise the deadlock-ordering path, asserting zero deadlock errors surface to the client.

**These run in CI, not just locally.**

### 7.2 Property tests (Hypothesis)

Generate arbitrary sequences of top-ups, transfers, and reversals against a small wallet set; assert the same four invariants hold after every sequence. This catches the cases you didn't think to write.

### 7.3 Targeted tests

- Idempotency: same key + same payload → identical response, business logic ran once (assert via a spy or a ledger-row count)
- Idempotency: same key + different payload → `422`
- Idempotency: concurrent duplicate keys → exactly one processes, other gets `409`
- Authz: customer requesting another customer's wallet → `404`, not `403`
- Rate limiter: burst past the limit → `429` with correct `Retry-After`; Lua atomicity under concurrent load
- Rate limiter: Redis down → fails open, logs, increments the degraded metric
- State machine: every illegal transition → `409`
- Audit chain: tamper with a row directly in the DB → `/verify` reports it

### 7.4 Coverage

Aim for meaningful coverage on `services/` specifically. Don't chase a global percentage — state the services-layer number in the README and leave it at that.

---

## 8. CI Pipeline (GitHub Actions)

```
lint (ruff)
  → type-check (mypy, strict on services/ and core/)
  → migration drift check
  → unit tests
  → integration + concurrency tests (postgres + redis services)
  → reconciliation assertion (drift must be 0)
  → build Docker image
```

### 8.1 Migration drift check

```bash
alembic upgrade head
alembic revision --autogenerate -m "drift-check"
# assert the generated migration body is empty, then discard
```

Catches models and migrations silently falling out of sync — the single most common real-world breakage in this stack, and something almost no portfolio repo checks. Worth one line in the README.

---

## 9. Operational Requirements

- `docker compose up` brings up api + postgres + redis + worker, runs migrations, seeds demo data (3 users across all three roles, funded wallets). One command, no manual steps.
- **Graceful shutdown:** SIGTERM stops accepting new requests, drains in-flight ones with a timeout, closes the pool. The worker finishes its current batch before exiting.
- `/health` (liveness) and `/ready` (readiness, actually pings both dependencies) are **separate endpoints**. Explain the difference in the README — conflating them is a common mistake.
- Config via environment variables, validated at startup with Pydantic Settings. The app refuses to boot on missing or malformed config rather than failing at first use.
- Two DB roles (`payflow_migrator`, `payflow_app`) per §2.3.

---

## 10. Build Order

Ordered so that the highest-signal artifact (§7.1) exists as early as possible.

1. Scaffold: FastAPI + Postgres + Redis + Alembic + compose + CI skeleton (lint/type-check green)
2. `Money` value object, config, error catalogue, structured logging middleware
3. Auth (Argon2, JWT, refresh rotation) + RBAC dependency with ownership rules
4. Ledger core: `Wallet`, `Transaction`, `LedgerEntry`, DB constraints, transfer with deterministic lock ordering
5. **Money-conservation test suite** — write it here, not at the end. It shapes the design.
6. Reconciliation endpoint + job
7. Idempotency layer (insert-first flow) + its tests
8. Audit log with hash chain + verify endpoint
9. Rate limiter (token bucket, Lua) + middleware + tests
10. Metrics endpoint + k6 load test + the measured optimization
11. Transaction state machine + reversals
12. Transactional outbox + worker
13. Sliding window algorithm (second algorithm — genuinely optional)
14. README: diagram, per-feature paragraphs, load-test numbers, design doc, "what I'd do next"

---

## 11. README Structure

Reviewers read the README and maybe two files. Optimize for that.

1. **One-paragraph pitch** — what it is, what makes it non-trivial (double-entry + provable correctness)
2. **Architecture diagram** — load balancer → API replicas → Postgres primary/replica → Redis → worker
3. **Quickstart** — `docker compose up`, then a curl that does a transfer and shows the ledger
4. **How correctness is proven** — the reconciliation command, the concurrency suite, sample output showing zero drift. _Put this high; it's the differentiator._
5. **One paragraph each:** double-entry ledger, idempotency (including the insert-first race fix), atomicity + lock ordering, audit hash chain, rate limiting (Lua atomicity + fail-open), RBAC + the 404-not-403 choice, outbox
6. **Load test results** — k6 output, and the before/after optimization from §4.2
7. **Design decisions & trade-offs** — pessimistic over optimistic locking; at-least-once over exactly-once; fail-open over fail-closed; keyset over offset. Each with its rationale.
8. **Scale to 100x** — where the bottleneck moves first (Postgres write path), and the fix (shard by user_id, partition ledger by month, async posting via queue, read replicas for audit/reporting)
9. **What I'd do next** — multi-currency with FX, ledger partitioning, event stream for audit, distributed tracing
10. **How AI tools were used** — specific and honest. "Claude Code scaffolded routers and repositories from this spec; I designed the ledger model, lock ordering, and idempotency flow, and wrote the concurrency suite by hand." Vague "used ChatGPT" mentions read badly; specific ones read well.

---
