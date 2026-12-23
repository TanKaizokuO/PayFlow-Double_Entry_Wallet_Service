# PayFlow: Build Plan

Status: plan for autonomous phase-by-phase build. Written 2026-12-18.
Inputs: `PayFlow_Project_Spec.md` (the spec, cited as "§N") and `RESEARCH.md` (cited as "R§N").
Audience: builder agents (Claude Sonnet), one phase per session. Each phase is scoped to at most about 10 files or 30 edits.
Goal: a portfolio backend project for job hunting. A reviewer should be able to run one command and see correctness proven.
Never push to GitHub. Never add a git remote.

---

## 1. Summary, stack, repo layout

### 1.1 Summary
PayFlow is a double-entry wallet ledger service. Balances are a cached projection of an append-only `ledger_entries` table, and the database itself enforces the invariants: non-negative balances, balanced transactions, and an append-only ledger and audit log. The service has insert-first idempotency (with the sweep race from R§6 fixed), pessimistic locking with deterministic lock ordering, a hash-chained audit log, a transactional outbox, a self-built Redis Lua rate limiter, RBAC with ownership checks (404, not 403), Prometheus metrics, and structured logs with PII redaction.

The headline is that the service proves its own correctness, through:
- a reconciliation command
- a money-conservation concurrency suite
- a Hypothesis stateful model
- a Jepsen-style history checker driven by a seeded fault injector
- a crash test for idempotency

Measured numbers (k6 before/after) and a 60-second `make demo` finish it.

### 1.2 Stack (the spec's stack, §1. Deviations are marked with D-numbers; see section 5)

| Layer | Choice |
|---|---|
| Language / packaging | Python 3.12, `uv` (lockfile committed), `src/` layout, package `payflow` |
| API | FastAPI (async), uvicorn |
| DB | PostgreSQL 16 (`postgres:16-alpine`); SQLAlchemy 2.0 async + `asyncpg` for the runtime; SQLAlchemy Core for money movement, ORM for the rest |
| Migrations | Alembic, sync driver `psycopg` (v3), run as `payflow_migrator`; fixed revision IDs (section 3.0) |
| Cache / rate limit | Redis 7 (`redis:7-alpine`), `redis.asyncio`, Lua scripts |
| Validation / config | Pydantic v2, pydantic-settings (`PAYFLOW_` prefix) |
| Auth | PyJWT (HS256), argon2-cffi; refresh rotation stored in DB with reuse detection |
| Logging | structlog JSON with a redaction processor |
| Metrics | prometheus-client |
| Tests | pytest, pytest-asyncio, Hypothesis, httpx (ASGITransport), pytest-timeout; real Postgres and Redis from compose (D-03) |
| Lint / types | ruff (lint + format), mypy (strict on `core/` and `services/`), import-linter (layer contracts, §6) |
| Load | k6 via the `grafana/k6` Docker image (fallback in D-12) |
| Containers | one `compose.yaml`: postgres, redis, migrate (one-shot), api, worker; profiles `obs` (Prometheus and Grafana) and `load` (k6) |
| CI | `.github/workflows/ci.yml` is written for the portfolio but never pushed; `make ci` runs the same steps locally |

### 1.3 Repository layout (repo root = this directory)
```
PayFlow/
  AGENTS.md  CLAUDE.md (contains "@AGENTS.md")  README.md  BUILD_PLAN.md
  PayFlow_Project_Spec.md  RESEARCH.md
  pyproject.toml  uv.lock  Makefile  compose.yaml  Dockerfile  .env.example  .gitignore  .importlinter
  alembic.ini
  migrations/            env.py, script.py.mako, versions/0001_... 0008_...
  docker/
    postgres/init/01-roles.sql      # roles payflow_migrator, payflow_app; DBs payflow, payflow_test
    prometheus/prometheus.yml  grafana/...   (P23)
  src/payflow/
    main.py              # app factory create_app(), lifespan
    routers/             # HTTP only: auth.py wallets.py transactions.py admin.py health.py
    services/            # auth.py wallets.py ledger.py transaction_state.py idempotency.py audit.py
                         # side_effects.py reconciliation.py outbox.py ratelimit_policy.py
    repositories/        # users.py tokens.py wallets.py ledger.py idempotency.py audit.py outbox.py reconciliation.py
    models/              # SQLAlchemy models (base.py + one module per aggregate)
    schemas/             # Pydantic request/response models
    middleware/          # request_context.py logging.py metrics.py ratelimit.py
    ratelimit/           # lua/*.lua, limiter.py (token bucket, sliding log, sliding counter)
    workers/             # __main__.py runner, outbox.py reconcile.py sweeper.py rl_flush.py
    core/                # config.py money.py errors.py logging.py db.py redis.py security.py
                         # authz.py metrics.py faults.py pagination.py clock.py
    cli.py               # `python -m payflow.cli reconcile|seed|verify-audit`
  tests/
    conftest.py          # env, markers, shared fixtures
    support/             # factories.py, invariants.py (wrap repositories/reconciliation), api.py helpers
    unit/  integration/  concurrency/  property/  history/  crash/
  loadtest/              # k6 scripts + seed_volume.py
  scripts/               # demo.py, wait_for.py, drift_check.sh
  docs/
    build-log.md  decisions.md  failure-modes.md  design.md
    proof/               # committed raw outputs: reconcile, history checker, k6 before/after, demo transcript
  logs/                  # gitignored; long jobs write <name>.log and <name>.done
```

Layer rules (§6, enforced by import-linter from P01):
- `routers` must not import `models`, `repositories` or `sqlalchemy`.
- `services` must not import `models`. They use repositories, which return dataclasses or Row mappings.
- Only `core/money.py` constructs `Money`.
- `core` imports nothing from the other layers.

---

## 2. Scope

### 2.1 In scope (MVP)
All of spec §2 to §9 and §11:
- Money as integer minor units, plus the DB invariants and two DB roles.
- The double-entry ledger, top-up and transfer, and reconciliation (endpoint, CLI and nightly worker).
- The transaction state machine and reversals.
- Insert-first idempotency (corrected, see below).
- Pessimistic locking with sorted lock order, `lock_timeout`, and retry on 40001/40P01.
- The hash-chained audit log with a verify endpoint.
- The transactional outbox with a `SKIP LOCKED` publisher and an idempotent fake consumer.
- The rate limiter: token bucket and sliding window log, both in Lua. Per-route and per-role policies, fail-open by default, login 5/min/IP, account lockout, admin view and config.
- RBAC with ownership checks.
- Metrics, logging with redaction, keyset pagination, and the RFC 7807 error catalogue.
- Health and readiness checks, graceful shutdown, one-command Docker with seed data.
- CI workflow file, migration drift check, import-linter.
- k6 load test and the measured optimization.
- README and design doc.

RESEARCH differentiators chosen (R§4, R§6):
1. **Idempotency sweep race fixed** (R§6.1, D-05). The business write and the idempotency-key completion commit in one DB transaction. `transactions.idempotency_key_id` is UNIQUE, so the database guarantees at most one posting per key. The crash test kills the process at every fault point and checks for no double-post (P10).
2. **Hypothesis `RuleBasedStateMachine`** with the invariants checked after every rule (P20).
3. **Jepsen-style history checker plus a seeded fault injector.** It prints the seed on failure, and `make verify` is part of CI (P21).
4. **Sliding window log vs counter benchmark** (a measured decision, P16).
5. **60-second `make demo`**: transfer, ledger, reconcile with zero drift, a tamper caught by `/verify` (P23). A captured transcript goes into `docs/proof/`.
6. **Failure-mode table** (crash at each step) in `docs/failure-modes.md` (P10), and a 1,500-word design doc (P25).
7. **Grafana dashboard** with `ledger_drift_minor` (optional compose profile `obs`, P23).

### 2.2 Deferred (listed in the README under "What I'd do next")
- TLA+ model (R§4.5). Needs Java and TLC, which are not in the toolchain, and it is L effort.
- Live public instance and a recorded video. No deploy and no push. A text transcript replaces the video.
- Debezium/CDC outbox variant, multi-currency with FX accounts, ledger partitioning, distributed tracing (OpenTelemetry), read replicas.
- Pushing to GitHub or running GitHub Actions. The workflow is written and mirrored by `make ci`.

### 2.3 Minimum demoable cut (if time runs out)
P00 to P11 plus P19 (Docker) and P25 (README) together make a credible project: ledger, conservation suite, reconciliation, idempotency with the crash test, and the audit chain. If phases are BLOCKED, prioritise in that order.

---

## 3. Phases

### 3.0 Phase index and migration numbering
Alembic revisions use fixed IDs (`alembic revision --rev-id 000N -m ...`), each chained to the previous one. Only the phase listed may create a migration. If another phase needs a schema change, it must record a deviation and use the next free number after 0008 (0009, 0010, ...).

| Phase | Title | Migration |
|---|---|---|
| P00 | Scaffold, tooling, repo guides | – |
| P01 | Core: config, Money, errors, logging + redaction, request context | – |
| P02 | DB layer, roles, Alembic baseline, health/ready, test harness, drift check | `0001_baseline` |
| P03 | Auth: users, Argon2, JWT, refresh rotation, logout, lockout | `0002_auth` |
| P04 | Ledger schema + DB-level invariants | `0003_ledger` |
| P05 | RBAC + ownership; wallet create/get | – |
| P06 | Money movement: top-up, transfer, lock ordering, retries, state module, side-effects hook | – |
| P07 | Reconciliation: invariant queries, service, endpoint, CLI | – |
| P08 | Money-conservation concurrency suite | – |
| P09 | Idempotency (insert-first, atomic completion) | `0004_idempotency` |
| P10 | Fault points, stale sweeper, crash test, failure-modes doc | – |
| P11 | Hash-chained audit log, list + verify | `0005_audit` |
| P12 | Reversals and illegal-transition tests | – |
| P13 | Keyset pagination: wallet transactions | – |
| P14 | Metrics (`/metrics`, RED + domain) | – |
| P15 | Rate limiter: token bucket (Lua), middleware, policies, admin endpoints | – |
| P16 | Sliding window log + counter, benchmark | – |
| P17 | Transactional outbox + publisher + idempotent consumer | `0006_outbox` |
| P18 | Worker process: loops, rate-limit flush, graceful shutdown | `0007_rate_limit_metrics` |
| P19 | Docker image, full compose, seed, API graceful shutdown, smoke test | – |
| P20 | Hypothesis RuleBasedStateMachine | – |
| P21 | Seeded fault injector + Jepsen-style history checker | – |
| P22 | k6 load test + measured optimization | `0008_ledger_wallet_keyset_idx` |
| P23 | `make demo`, tamper demo, transcript, Grafana profile | – |
| P24 | CI workflow, `make ci`, coverage of services | – |
| P25 | README, design doc, final polish | – |

Phase dependencies: each phase depends on the one before it, unless the phase says otherwise.

---

### P00: Scaffold, tooling, repo guides
- **Goal:** an empty but green repo that later phases can build on.
- **Read:** §1, §6, §8; this plan's sections 1, 4 and 5.
- **Files (about 10):**
  - `pyproject.toml`: project, deps, ruff, mypy, pytest config.
  - `uv.lock`
  - `Makefile`
  - `compose.yaml`: postgres and redis only for now, ports `127.0.0.1:54330` and `127.0.0.1:63790`, with healthchecks. Mount `docker/postgres/init`.
  - `docker/postgres/init/01-roles.sql`
  - `.env.example`
  - `.gitignore`: `.venv`, `logs/`, `__pycache__`, `.env`, `.hypothesis`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `coverage*`
  - `.importlinter`
  - `AGENTS.md`
  - `CLAUDE.md`
  - `docs/build-log.md`
  - `docs/decisions.md`: copy section 5's decisions as D-01... entries.
  - `src/payflow/__init__.py`
  - `tests/unit/test_smoke.py`
- **Steps:**
  1. Run `git init -b main` in this directory. Never add a remote.
  2. `uv init --package`-style layout. Python is pinned with `requires-python = ">=3.12,<3.13"`.
  3. `uv add` the runtime deps: fastapi, uvicorn[standard], sqlalchemy[asyncio], asyncpg, psycopg[binary], alembic, pydantic, pydantic-settings, redis, pyjwt, argon2-cffi, structlog, prometheus-client, httpx.
  4. `uv add --dev` the dev deps: pytest, pytest-asyncio, pytest-timeout, hypothesis, ruff, mypy, import-linter, pytest-cov.
  5. pytest config:
     - `asyncio_mode = "auto"`
     - `asyncio_default_fixture_loop_scope = "session"`
     - markers `int`, `slow`
     - `timeout = 120`
  6. `01-roles.sql` creates:
     - `payflow_migrator` (LOGIN, password `payflow_migrator`)
     - `payflow_app` (LOGIN, password `payflow_app`)
     - databases `payflow` and `payflow_test`, both OWNER `payflow_migrator`
     - `GRANT CONNECT` to `payflow_app`
     - Dev passwords only. Document this in `.env.example`.
  7. Makefile targets, each a stub that works or prints "not yet (phase PNN)":
     - `setup`: `uv sync`, copy `.env.example` to `.env` if missing, then `docker pull` postgres:16-alpine, redis:7-alpine, grafana/k6, python:3.12-slim in the background, writing `logs/pull.log` and `logs/pull.done`.
     - `deps-up`, `deps-down`, `fmt`, `lint`, `typecheck`, `imports`, `test`, `check`
     - `test-int`, `test-concurrency`, `test-property`, `verify`, `drift`, `migrate`, `up`, `down`, `demo`, `load`, `ci`
     - `check` = `lint` + `fmt-check` + `typecheck` + `imports` + `test` (unit). It needs no Docker.
  8. `AGENTS.md` is the canonical repo guide. It contains:
     - the purpose
     - the layer rules (section 1.3)
     - the commands (4.2)
     - the phase protocol (4.1) in condensed form
     - "never add a git remote, never push"
     - "never weaken tests"
     - code style (4.3)
     - where docs live
     - a pointer to `BUILD_PLAN.md`
     `CLAUDE.md` is exactly `@AGENTS.md`.
  9. First commit: the spec, RESEARCH, the plan, and the scaffold.
- **Acceptance:**
  - `make setup && make check` passes.
  - `make deps-up` brings postgres and redis up healthy.
  - `docker compose exec postgres psql -U payflow_migrator -d payflow -c 'select 1'` works.
  - `git remote -v` is empty.
  - `git tag phase/P00` exists.

### P01: Core: config, Money, errors, logging + redaction, request context
- **Goal:** the pure core modules, all unit-tested, with no DB.
- **Read:** §2.1, §4.3, §5.2, §9 (config bullet).
- **Files:**
  - `core/config.py`: `Settings`, all env vars from 4.4. Validate on startup, and fail fast if `PAYFLOW_JWT_SECRET` is under 32 characters, or a default, when `PAYFLOW_ENV=production`.
  - `core/money.py`:
    - `Money(amount_minor:int, currency:str)`, frozen dataclass
    - currency must be in `settings.currencies`
    - rejects bool and float
    - `__add__`/`__neg__` only for the same currency
    - parse from minor units only
  - `core/errors.py`:
    - `ErrorCode` enum plus the catalogue (4.6)
    - `AppError(code, detail, **ext)`
    - handlers that render `application/problem+json` with `type=https://payflow.dev/errors/<kebab-code>`, `title`, `status`, `code`, `detail`, `instance`, `request_id`
    - FastAPI `RequestValidationError` maps to `VALIDATION_FAILED` (422)
    - unhandled exceptions map to `INTERNAL_ERROR` (500), with no stack in the body
  - `core/logging.py`: structlog JSON config plus a redaction processor. It:
    - drops keys matching `password|token|secret|authorization|refresh|access_token`
    - masks emails as `a***@d***.com`
    - recurses into nested dicts
  - `core/clock.py`: `utcnow()`
  - `middleware/request_context.py`:
    - pure ASGI
    - takes `X-Request-ID` (if it is valid, up to 64 characters of `[A-Za-z0-9-_]`) or generates a ULID-like hex
    - contextvar
    - echoes the response header
  - `middleware/logging.py`: one JSON line per request with `request_id`, `user_id` (contextvar, set later by auth), `route` (template), `method`, `status`, `latency_ms`.
  - `main.py`: `create_app()` with middleware and error handlers.
  - Unit tests:
    - `tests/unit/test_money.py`
    - `test_errors.py`
    - `test_redaction.py`: show that tokens and passwords never appear in captured logs.
    - `test_config.py`
- **Acceptance:**
  - `make check`.
  - A unit test asserts that a problem+json body contains `code` and `request_id`.

### P02: DB layer, roles, Alembic baseline, health/ready, test harness, drift check
- **Goal:** real Postgres and Redis wiring, the integration-test harness, and the drift check.
- **Read:** §2.3 (roles), §8.1, §9.
- **Files:**
  - `core/db.py`:
    - async engine as `payflow_app`, `pool_size`/`max_overflow` from settings
    - `session_scope()` context manager
    - `transaction(isolation="READ COMMITTED")` helper
  - `core/redis.py`: client factory with a `ping()` helper.
  - `models/base.py`: `DeclarativeBase` with a naming convention for constraints.
  - `alembic.ini`
  - `migrations/env.py`: uses `PAYFLOW_MIGRATOR_DATABASE_URL`, sync psycopg, `target_metadata = Base.metadata`, `compare_type=True`.
  - `migrations/versions/0001_baseline.py`:
    - `ALTER DEFAULT PRIVILEGES FOR ROLE payflow_migrator IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO payflow_app`
    - `GRANT USAGE, SELECT ON SEQUENCES`
    - `GRANT USAGE ON SCHEMA public TO payflow_app`
    - `CREATE EXTENSION IF NOT EXISTS pgcrypto`, only if needed. Prefer Python-side UUIDs.
  - `routers/health.py`:
    - `/health` always returns 200 `{status:"ok"}`
    - `/ready` pings Postgres (`SELECT 1`) and Redis
    - `/ready` returns 503 `DEPENDENCY_UNAVAILABLE` naming the failing dependency
  - `tests/conftest.py` + `tests/support/db.py`:
    - The session fixture sets `PAYFLOW_DATABASE_URL` and `PAYFLOW_MIGRATOR_DATABASE_URL` to `payflow_test`.
    - As migrator, it runs `DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION payflow_migrator; GRANT USAGE ON SCHEMA public TO payflow_app`, then `alembic upgrade head` programmatically.
    - It provides an `app` fixture plus an httpx `AsyncClient(ASGITransport)`.
    - A per-test `clean_db` fixture runs, as migrator, `TRUNCATE <all app tables> RESTART IDENTITY CASCADE` and then re-seeds system wallets (from P04).
    - Redis uses db 15 with `FLUSHDB` per test.
    - Every test under `integration/`, `concurrency/`, `property/`, `history/` and `crash/` is auto-marked `int`.
  - `scripts/drift_check.sh`: `alembic upgrade head`, then `alembic revision --autogenerate -m drift --rev-id drift_tmp` into a temp dir (use `--version-path` to a temp dir, or generate and grep). It fails if `upgrade()` contains any op other than `pass`, and it always deletes the temp file.
  - `tests/integration/test_health.py`: covers ready OK, and ready 503 when Redis is pointed at a dead port.
- **Acceptance:**
  - `make check`
  - `make test-int`
  - `make drift` exits 0.
  - `make migrate` works on the dev DB.

### P03: Auth: users, Argon2, JWT, refresh rotation, logout, lockout
- **Read:** §2.2 (User), §3.7 (login lockout bullet only), §5 auth routes.
- **Migration `0002_auth`:**
  - `users`: id uuid pk, email citext-free lowercase unique, password_hash, role enum(admin, support, customer), created_at.
  - `refresh_tokens`: jti pk, user_id fk, family_id, expires_at, revoked_at null, replaced_by null, created_at.
- **Files:**
  - `models/user.py`
  - `models/token.py`
  - the migration
  - `core/security.py`:
    - Argon2 hasher with params from settings; tests use low cost
    - JWT encode/decode with `sub`, `role`, `jti`, `type` (access or refresh), `exp`
  - `repositories/users.py`
  - `repositories/tokens.py`
  - `services/auth.py`:
    - register: role is always customer. Admin and support are created only by seed or CLI.
    - login: on a wrong password, increment Redis `auth:fail:{user_id}`. At `PAYFLOW_LOGIN_LOCKOUT_THRESHOLD` (5) within the window, lock for `PAYFLOW_LOGIN_LOCKOUT_S` and return 423 `AUTH_ACCOUNT_LOCKED`. Success resets the counter. An unknown email takes the same time path (a dummy verify) and returns the same 401.
    - refresh: rotation. Presenting a revoked or already-replaced refresh token revokes the whole family and returns 401 `AUTH_REFRESH_REUSED`.
    - logout: revoke the refresh family, and put the access `jti` in the Redis denylist with TTL = remaining exp.
  - `schemas/auth.py`
  - `routers/auth.py`
  - `core/deps.py`: `current_user` dependency. It decodes the token, checks the denylist, and sets the `user_id` contextvar for logs.
  - Tests:
    - `tests/unit/test_security.py`
    - `tests/integration/test_auth.py`: register, login, refresh rotation, reuse detection, logout invalidates access, lockout after 5 failures, unknown email gives 401.
- **Acceptance:**
  - `make check`
  - `make test-int`
  - `make drift`

### P04: Ledger schema + DB-level invariants
- **Goal:** the schema in which the database enforces the ledger rules.
- **Read:** §2.1 to §2.3, §3.1, §3.2 (statuses only).
- **Migration `0003_ledger`:**
  - `wallets`:
    - columns: id uuid pk, user_id uuid fk null (null means a system wallet), kind enum(user, system), currency char(3), balance_minor bigint default 0, version bigint default 0, created_at
    - UNIQUE(user_id, currency)
    - UNIQUE(kind, currency) WHERE kind='system' (partial unique index)
    - UNIQUE(id, currency), the target of the composite FK
    - `CHECK (kind='system' OR balance_minor >= 0)`, named `wallet_balance_non_negative` (D-06)
    - `CHECK ((kind='system') = (user_id IS NULL))`
  - `transactions`:
    - columns: id uuid pk, kind enum(topup, transfer, reversal), status enum(pending, posted, failed, reversed), amount_minor bigint CHECK > 0, currency, initiated_by uuid fk users, from_wallet_id, to_wallet_id, reverses_transaction_id uuid null fk UNIQUE, reversed_by uuid null fk, failure_code text null, request_id text null, created_at, updated_at
    - The `idempotency_key_id` column is added in P09.
  - `ledger_entries`:
    - columns: id bigint identity pk, transaction_id fk, wallet_id, currency, amount_minor bigint CHECK <> 0, created_at
    - FK (wallet_id, currency) references wallets(id, currency)
    - index on transaction_id only
    - Deliberately **no** (wallet_id, created_at) index yet (D-13, added in P22). Use a plain index on wallet_id so FK lookups and reconciliation are not pathological.
  - Constraint trigger `ledger_txn_balanced`: `AFTER INSERT ON ledger_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW`. It raises an exception (SQLSTATE `23514`) if `SUM(amount_minor) <> 0 OR COUNT(*) < 2` for NEW.transaction_id.
  - Revokes: `REVOKE UPDATE, DELETE, TRUNCATE ON ledger_entries FROM payflow_app`.
  - Trigger `transactions_immutable`: `BEFORE UPDATE ON transactions`. It allows changes only to `status`, `reversed_by`, `failure_code` and `updated_at`. The trigger function compares OLD and NEW for the other columns.
- **Files:**
  - `models/ledger.py`: Wallet, Transaction, LedgerEntry, enums.
  - the migration
  - `repositories/wallets.py`:
    - `create`, `get`, `get_by_user_currency`
    - `lock_for_update(ids: list[UUID])`: sorts internally and selects `FOR UPDATE` in a single `ORDER BY id` query, then asserts the count.
    - `apply_delta(wallet_id, delta)`: `balance_minor = balance_minor + :d, version = version + 1`.
    - `ensure_system_wallets(currencies)`: idempotent upsert.
  - `repositories/ledger.py`: `insert_transaction`, `insert_entries`, `update_status`, `get_transaction`, `entries_for_transaction`.
  - `tests/support/factories.py`: create user and wallet, fund through a real top-up later. For now, insert a balanced system to user entry pair.
  - `tests/integration/test_db_invariants.py`, connecting as the app role. It checks that:
    - a negative balance raises a check violation
    - an unbalanced entry set fails at COMMIT
    - a single-entry transaction fails
    - UPDATE or DELETE on ledger_entries raises permission denied
    - a currency mismatch between an entry and its wallet raises an FK violation
    - updating `amount_minor` on transactions raises
    - a system wallet may go negative
- **Acceptance:**
  - `make test-int`
  - `make drift`
  - `make check`

### P05: RBAC + ownership; wallet create/get
- **Read:** §3.8, §5 wallet routes, §2.2.
- **Files:**
  - `core/authz.py`:
    - `Role` enum
    - `OwnershipRule` protocol: `async def owns(user, resource_id, session) -> bool`
    - `require(*roles, ownership: OwnershipRule | None = None, read_only_for: set[Role] = {support})` returns a FastAPI dependency.
    - Rules: customers need ownership, and a non-owned or missing resource gives 404 `RESOURCE_NOT_FOUND`. Support may read everything but may not call money-moving routes; a role that is not allowed gives 403 `FORBIDDEN` (role failures are not resource-specific, so they do not leak). Admin may do everything.
    - Ownership rules `WalletOwner` and `TransactionParticipant` live here and use the repositories.
  - `services/wallets.py`:
    - create wallet: one per (user, currency); a duplicate gives 409 `WALLET_ALREADY_EXISTS`; currency must be in the allowlist
    - get
  - `schemas/wallets.py`: amounts are serialised as integer `amount_minor` plus `currency`. Never floats.
  - `routers/wallets.py`: `POST /v1/wallets` and `GET /v1/wallets/{id}`. Idempotency is added in P09.
  - Tests:
    - `tests/unit/test_authz.py`: role matrix, with fake rules.
    - `tests/integration/test_wallets.py`:
      - a customer reading another customer's wallet gets **404, and the body is identical to the random-UUID 404**
      - support can read any wallet
      - creating a duplicate wallet gives 409
      - an unauthenticated request gives 401
- **Acceptance:**
  - `make check`
  - `make test-int`
  - `grep -rn "role ==" src/payflow/routers` returns nothing.

### P06: Money movement: top-up, transfer, lock ordering, retries, state module, side-effects hook
- **Read:** §3.1, §3.2, §3.4, §5 (topup, transfer, GET transaction).
- **Files:**
  - `services/transaction_state.py`:
    - the single transition table `{pending:{posted,failed}, posted:{reversed}}`
    - `assert_transition(from,to)` raises `AppError(TRANSACTION_ILLEGAL_TRANSITION, 409)`
    - nothing else in the codebase compares statuses for transitions
  - `services/side_effects.py`:
    - `DomainChange` dataclass with `actor_id`, `action`, `entity_type`, `entity_id`, `before: dict|None`, `after: dict|None`, `event_type: str|None`, `payload: dict`, `request_id`
    - `async def record(conn, change)`: a no-op for now. P11 adds audit, and P17 adds outbox.
    - It is called inside the business transaction, just before commit.
  - `services/ledger.py`:
    - `topup(actor, wallet_id, amount)`: debits the currency's system wallet and credits the user's wallet. Customers may top up only their own wallets. Admin may top up any wallet.
    - `transfer(actor, from_wallet, to_wallet, amount)`:
      - check the same currency, else `CURRENCY_MISMATCH` (422)
      - from ≠ to, else `SAME_WALLET_TRANSFER` (422)
      - the actor must own `from_wallet`, else 404
      - `to_wallet` must exist, else 404 `RESOURCE_NOT_FOUND`. Note in the build log the decision that any existing wallet may receive a transfer.
    - Flow, in one DB transaction:
      1. `SET LOCAL lock_timeout = :ms`
      2. `lock_for_update(sorted ids)`
      3. check the balance in the app to give a nice 422 `WALLET_INSUFFICIENT_FUNDS` with a detail of the balance and the requested amount. The DB CHECK is the backstop.
      4. insert the transaction as `pending`
      5. insert the 2 entries
      6. `apply_delta` for each wallet
      7. `assert_transition(pending, posted)` and update
      8. `side_effects.record`
      9. commit
    - On insufficient funds, roll back, then write a separate committed transaction row with `status=failed` and `failure_code` (no entries, pending→failed).
    - Retry wrapper `with_tx_retry`:
      - on SQLSTATE `40001`/`40P01`, retry up to `PAYFLOW_TX_MAX_RETRIES` (3) with jittered backoff (base 20 ms × 2^n ± 50%)
      - log `tx_retry` with the attempt, sqlstate and transaction id
      - increment a counter hook (the metric comes in P14)
      - when retries are exhausted, return 503 `CONCURRENCY_RETRY_EXHAUSTED`
      - `55P03` (lock timeout) gives 503 `LOCK_TIMEOUT` with `Retry-After: 1`
    - Use SQLAlchemy Core statements here (§1).
  - `schemas/transactions.py`
  - `routers/transactions.py`: `POST /v1/transactions/transfer` and `GET /v1/transactions/{id}`. GET uses the `TransactionParticipant` rule; support and admin can read everything.
  - Add `POST /v1/wallets/{id}/topup` to `routers/wallets.py`.
  - Tests:
    - `tests/unit/test_transaction_state.py`: every pair in the 4×4 status matrix.
    - `tests/integration/test_transfers.py`:
      - happy paths
      - insufficient funds gives 422 plus a recorded failed transaction
      - cross-currency gives 422
      - same wallet gives 422
      - non-owned source gives 404
      - support calling transfer gives 403
      - a lock-timeout test: hold the lock from a second connection, with `PAYFLOW_LOCK_TIMEOUT_MS=300` in the test, and expect 503 `LOCK_TIMEOUT`
- **Acceptance:**
  - `make check`
  - `make test-int`

### P07: Reconciliation: invariant queries, service, endpoint, CLI
- **Read:** §3.1 (Reconciliation), §7.1 (the four invariants).
- **Files:**
  - `repositories/reconciliation.py`: set-based SQL for the invariants:
    - **I1** conservation: per currency, `SUM(ledger_entries.amount_minor) = 0`.
    - **I2** no user wallet has a negative balance.
    - **I3** projection equals truth: per wallet, `balance_minor = COALESCE(SUM(entries),0)`. Return the drifting wallets with cached, ledger and drift values.
    - **I4** every `posted` or `reversed` transaction has ≥2 entries summing to 0, and every `failed` or `pending` transaction has 0 entries.
    - **I5** (stub returning pass until P09): at most one transaction per idempotency key.
    - **I6** (stub until P12): every reversal's entries negate its original's entries, and the original is `reversed` with `reversed_by` set.
  - `services/reconciliation.py`: `run() -> ReconcileReport{ok, checked_wallets, total_drift_minor, drifts[], invariants{I1..I6: {ok, violations[]}}, started_at, duration_ms}`. Run it in a `REPEATABLE READ READ ONLY` transaction so the snapshot is consistent (D-10).
  - `schemas/admin.py`
  - `routers/admin.py`: `POST /v1/admin/reconcile`, admin only. It returns 200 with the report; `ok:false` is logged at error level.
  - `cli.py`: `python -m payflow.cli reconcile [--json]` exits 1 when not ok. Also `seed-system` (ensure system wallets).
  - Tests:
    - `tests/support/invariants.py`: `assert_all_invariants(conn)`, which calls the repository and raises with the full report. Every later suite uses it.
    - `tests/integration/test_reconcile.py`:
      - a clean state gives ok
      - corrupt a projection as migrator (`UPDATE wallets SET balance_minor=...`): I3 fails, and the CLI exits 1
- **Acceptance:**
  - `make test-int`
  - `uv run python -m payflow.cli reconcile` on the dev DB after `make migrate` exits 0.

### P08: Money-conservation concurrency suite
- **Read:** §7.1.
- **Files:**
  - `tests/concurrency/conftest.py`: an engine with pool 30; helpers to create 10 funded wallets.
  - `tests/concurrency/test_ring.py`:
    - 10 wallets, each funded with 10,000 minor units
    - 100 concurrent transfers in a ring (`i → i+1 mod 10`), random amounts from 1 to 3,000, seeded, via `asyncio.gather` through the service layer **and** a second variant through the HTTP client
    - some transfers must hit insufficient funds
    - assert I1 to I4, all `ok` responses posted, every 422 a recorded failed transaction, no 5xx
  - `tests/concurrency/test_bidirectional.py`:
    - 200 concurrent transfers, A→B and B→A interleaved
    - assert zero `40P01` reached the client (no 503 `CONCURRENCY_RETRY_EXHAUSTED`) and zero deadlock log lines
    - assert the invariants
    - add a control test with lock ordering **disabled** via an internal test-only flag `_unsorted_locks=True`. It is expected to produce deadlocks detected by Postgres; the retries must still keep the invariants. This proves the ordering matters. If it is flaky, mark it `xfail(strict=False)` with a build-log note.
  - `tests/concurrency/test_negative_never_observed.py`: a concurrent reader polls the balances during the load and asserts they are never negative.
  - Makefile: `test-concurrency` runs `pytest tests/concurrency` and then `python -m payflow.cli reconcile` against the test DB (§8: "reconciliation assertion").
- **Acceptance:**
  - `make test-concurrency` passes 3 times in a row. Run it in the background with logs if it takes over 2 minutes.
  - Record the wall time in the build log.

### P09: Idempotency (insert-first, atomic completion)
- **Read:** §3.3, R§3 (idempotency semantics), R§6.1, and D-05 here.
- **Migration `0004_idempotency`:**
  - `idempotency_keys`:
    - columns: id uuid pk, user_id fk, key text (≤255), method, path, request_hash char(64), status enum(in_progress, completed, failed), response_status int null, response_body jsonb null, transaction_id uuid null, attempt int default 1, locked_at, created_at, expires_at
    - UNIQUE(user_id, key), named `idem_key_unique_per_user`
    - index (status, locked_at) and index (expires_at)
  - `ALTER TABLE transactions ADD idempotency_key_id uuid NULL UNIQUE REFERENCES idempotency_keys(id) ON DELETE SET NULL`
- **Files:**
  - `models/idempotency.py`
  - the migration
  - `repositories/idempotency.py`
  - `services/idempotency.py`. Design (D-05):
    1. `begin(user, key, request_hash)` runs in **its own committed transaction**: `INSERT ... ON CONFLICT (user_id,key) DO NOTHING RETURNING id`. When there is no row:
       - SELECT the existing row.
       - `completed` with the same hash: replay the stored status and body with the header `Idempotent-Replay: true`, and increment the replays counter hook.
       - `completed` with a different hash: 422 `IDEMPOTENCY_KEY_REUSED`.
       - `in_progress`: 409 `IDEMPOTENCY_IN_PROGRESS` with `Retry-After: 1`.
       - `failed` with the same hash: reclaim with `UPDATE ... SET status='in_progress', attempt=attempt+1, locked_at=now() WHERE id=:id AND status='failed' RETURNING id`. If 0 rows, treat it as in_progress (409).
       - `failed` with a different hash: 422.
    2. Business: the service function receives `idem: IdemContext` and, **inside the same DB transaction as the ledger write**:
       - sets `transactions.idempotency_key_id = idem.id`
       - calls `complete(conn, idem, status_code, body, transaction_id)`, an UPDATE to `completed` guarded by `WHERE id=:id AND status='in_progress'`, asserting 1 row
       - commits once
    3. Deterministic business failures (4xx such as insufficient funds or currency mismatch) are stored as `completed` with their problem+json, in a separate transaction after the rollback (the Stripe convention, D-05). Unexpected errors or 5xx mark the key `failed` (retryable). A crash leaves it `in_progress`; see P10.
    - Request hash: `sha256(method + "\n" + route_template + "\n" + canonical_json(body))`. Canonical means sorted keys and no whitespace.
  - `core/deps.py`: `idempotency_key` dependency.
    - A missing `Idempotency-Key` header on a mutating money route gives 400 `IDEMPOTENCY_KEY_MISSING`.
    - Format: 1 to 255 printable ASCII characters.
  - Apply it to `POST /v1/wallets`, `/topup` and `/transfer`. `/reverse` is added in P12.
  - Routers convert the replayed `StoredResponse` into a `JSONResponse` with the same status code.
  - Activate I5 in reconciliation: every `completed` key with a 2xx response and a transaction_id references a `posted`/`reversed` transaction whose `idempotency_key_id` = key.
  - Tests in `tests/integration/test_idempotency.py`:
    - same key and payload gives an identical body and status, the replay header, and a ledger row count unchanged
    - different payload gives 422
    - 20 concurrent requests with the same key: exactly one 201, the rest 409 or replay, and exactly one transaction
    - a missing header gives 400
    - keys are per user: two users with the same key are both processed
    - a stored 422 is replayed as 422
    - a failed key can be retried
    - a forced unique violation on `transactions.idempotency_key_id` proves the DB backstop
- **Acceptance:**
  - `make test-int`
  - `make test-concurrency`
  - `make drift`

### P10: Fault points, stale sweeper, crash test, failure-modes doc
- **Read:** §3.3 (crash recovery), R§4.1, R§6.1.
- **Files:**
  - `core/faults.py`:
    - `fault_point(name: str)` is an async no-op unless `PAYFLOW_FAULTS` is set.
    - Spec format: `name=action[:arg][@prob]`, comma-separated.
    - Actions:
      - `crash`: `os._exit(137)`
      - `raise`: raise `InjectedFault`, mapped to 500
      - `delay:<ms>`
    - Probabilities come from `random.Random(PAYFLOW_FAULT_SEED)`.
    - Known point names, as constants:
      - `idem.after_begin`
      - `ledger.after_lock`
      - `ledger.before_commit`
      - `ledger.after_commit`
      - `idem.before_store_error`
      - `outbox.after_claim` (P17)
  - Insert the fault points into `services/ledger.py` and `services/idempotency.py`.
  - `services/idempotency.py`: add `sweep_stale(now)`. It sets `failed` on rows `in_progress` with `locked_at < now - stale_after`. This is safe **because** completion is atomic with the business commit: an `in_progress` row means the business transaction did not commit. As belt and braces, it skips rows whose `id` is referenced by `transactions.idempotency_key_id` and marks those `completed` from the transaction instead. It also adds `purge_expired(now)` (DELETE where expires_at < now; the FK uses ON DELETE SET NULL).
  - `cli.py`: add a `sweep` command.
  - `tests/crash/conftest.py`: starts `uvicorn payflow.main:create_app --factory` as a subprocess on a free port, against the test DB with a given `PAYFLOW_FAULTS`, and waits for `/ready`.
  - `tests/crash/test_crash_recovery.py`, parametrised over the points `idem.after_begin`, `ledger.after_lock`, `ledger.before_commit` and `ledger.after_commit`, each with `crash`:
    1. send a transfer with key K; the server dies
    2. restart the server without faults
    3. for `ledger.after_commit`: the retry replays `completed` (the business commit included completion)
    4. for the others: the retry gets 409 until `sweep` runs, with `stale_after` set to 1 s in the test
    5. after the sweep, the retry succeeds
    6. assert exactly one transaction for K, I1 to I5 pass, and the balances moved exactly once
  - `docs/failure-modes.md`: a table of each step, the crash point, the DB state after the crash, what a retry sees, and why there is no double-post. Include the spec's original race and why it was fixed.
- **Acceptance:**
  - `make test-int` (includes `crash/`)
  - the 4 crash cases pass

### P11: Hash-chained audit log, list + verify
- **Read:** §3.5, §5.1 (pagination for audit-logs).
- **Migration `0005_audit`:**
  - `audit_logs`:
    - columns: seq bigint pk (not an identity; assigned by the app under a lock), id uuid unique, actor_id uuid null, action text, entity_type, entity_id, before jsonb, after jsonb, request_id, created_at timestamptz, prev_hash char(64), hash char(64)
    - `REVOKE UPDATE, DELETE, TRUNCATE ON audit_logs FROM payflow_app`
    - index (created_at, seq)
- **Files:**
  - `models/audit.py`
  - the migration
  - `repositories/audit.py`
  - `services/audit.py`:
    - `append(conn, change)`:
      1. `SELECT pg_advisory_xact_lock(<const>)`
      2. read the last `(seq, hash)`
      3. `seq+1`
      4. `hash = sha256(canonical_json({seq, prev_hash, actor_id, action, entity_type, entity_id, before, after, request_id, created_at_iso}))`
      5. insert
    - Genesis `prev_hash` is 64 zeros.
    - One global chain (D-07). The lock is taken as the last step before commit, so it is held only briefly.
    - `verify()` walks the chain in batches of 1,000 ordered by seq. It reports the first break with `{seq, reason: hash_mismatch|prev_link|seq_gap}` and `checked`.
  - `services/side_effects.py`: `record()` now calls `audit.append`.
  - Audit actions:
    - `user.registered`
    - `wallet.created`
    - `transaction.posted` (topup/transfer, with wallet before and after balances)
    - `transaction.failed`
    - `transaction.reversed` (P12)
    - `ratelimit.policy_updated` (P15)
    - `reconcile.run`
  - Wire auth register and wallet create through `side_effects.record` too.
  - `core/pagination.py`: opaque cursor = base64url(JSON `{"t": iso, "id": str}`), with `limit` from 1 to 100 (default 50). A malformed cursor gives 422 `CURSOR_INVALID`.
  - `routers/admin.py`:
    - `GET /v1/admin/audit-logs`: admin and support, keyset on `(created_at, seq)` descending.
    - `GET /v1/admin/audit-logs/verify`: admin and support. It returns `{ok, checked, first_break}`.
  - Tests in `tests/integration/test_audit.py`:
    - each money op writes exactly one audit row in the same transaction. Force an audit failure with a fault point `audit.before_insert` raise, then assert the ledger rolled back.
    - verify is ok
    - tamper as migrator: (a) change `after`, (b) delete a middle row, (c) change a hash. Each case is detected with the correct reason and seq.
    - pagination has no duplicates or skips with concurrent inserts between pages
    - the app role cannot UPDATE audit_logs
- **Acceptance:**
  - `make test-int`
  - `make test-concurrency`: the audit lock does not break the suite. Note the wall-time change in the build log.
  - `make drift`

### P12: Reversals and illegal-transition tests
- **Read:** §3.2.
- **Files:**
  - `services/ledger.py`: add `reverse(actor, txn_id, reason)`. Allowed roles are support and admin. It requires an idempotency key.
    1. Lock the original transaction row with `SELECT ... FOR UPDATE`, then lock the wallets in sorted order.
    2. `assert_transition(original.status, reversed)`. Reversing a `failed`, `pending`, `reversed` or reversal transaction gives 409 `TRANSACTION_ILLEGAL_TRANSITION`. Reversing a reversal is illegal (D-08).
    3. Create a new transaction (kind=reversal, posted, `reverses_transaction_id`) whose entries are the negated originals.
    4. Update the original to `status=reversed, reversed_by=new.id`.
    5. Apply the deltas. If the recipient lacks funds, return 422 `WALLET_INSUFFICIENT_FUNDS`.
    6. Record the audit and the `transaction.reversed` event.
    - Entries are never mutated.
  - `routers/transactions.py`: `POST /v1/transactions/{id}/reverse`, body `{reason}`.
  - `repositories/reconciliation.py`: activate I6.
  - Tests in `tests/integration/test_reversals.py`:
    - reversing a transfer and reversing a top-up both restore balances
    - a second reverse gives 409
    - reversing a failed transaction gives 409
    - reversing a reversal gives 409
    - a customer gives 403
    - support succeeds
    - the original entries are byte-identical before and after
    - I6 passes
    - concurrent double-reverse with different keys: exactly one succeeds
  - Parametrise every illegal transition from the P06 matrix through the API where reachable.
- **Acceptance:** `make test-int`

### P13: Keyset pagination: wallet transactions
- **Read:** §5.1.
- **Files:**
  - `repositories/ledger.py`: `list_wallet_transactions(wallet_id, cursor, limit)`. It joins `ledger_entries` to `transactions` filtered by wallet_id, ordered by `(le.created_at DESC, le.id DESC)`. It returns the transaction plus the wallet's signed amount, in **one query**, with no N+1.
  - `schemas/transactions.py`: page schema `{items, next_cursor}`.
  - `routers/wallets.py`: `GET /v1/wallets/{id}/transactions` with the WalletOwner rule.
  - Tests in `tests/integration/test_pagination.py`:
    - 250 transactions paged at 50 give exactly 250 unique items in order
    - inserting new transactions between page fetches causes no duplicates or skips in the original set
    - a bad cursor gives 422
    - a non-owner gives 404
- **Acceptance:** `make test-int`

### P14: Metrics
- **Read:** §4.1.
- **Files:**
  - `core/metrics.py`: defines every metric in §4.1 exactly as named, plus:
    - `rate_limit_degraded_total`
    - `rate_limit_degraded` (gauge)
    - `outbox_published_total`
    - `idempotency_sweeps_total`
    - `audit_verify_breaks` (gauge)
    - Use a custom `CollectorRegistry` so tests can reset it.
  - `middleware/metrics.py`: pure ASGI. Label by route **template** (found by matching `app.routes`), never the raw path. Unmatched paths are labelled `"<unmatched>"`.
  - `routers/health.py`: add `GET /metrics`.
  - Instrument:
    - `transfers_total{status}` in the ledger service
    - `db_lock_retries_total` in `with_tx_retry`
    - `idempotency_replays_total`
    - `ledger_drift_minor` set by reconciliation (sum of |drift|)
    - `outbox_pending_events` comes in P17
  - Tests in `tests/integration/test_metrics.py`:
    - after one transfer, `/metrics` contains `transfers_total{status="posted"} 1.0`
    - the route label is the template (`/v1/wallets/{id}`)
    - after reconcile, the drift gauge is 0
- **Acceptance:**
  - `make test-int`
  - `make check`

### P15: Rate limiter: token bucket (Lua), middleware, policies, admin endpoints
- **Read:** §3.7.
- **Files:**
  - `ratelimit/lua/token_bucket.lua`:
    - KEYS[1]; ARGV: capacity, refill_per_ms, now_ms, cost, ttl_ms
    - `HMGET tokens ts`, refill, decide, `HSET`, `PEXPIRE ttl`
    - returns `{allowed, remaining, retry_after_ms, reset_ms}`
    - Use the Redis `TIME` inside the script for the clock (D-09), so clients cannot skew it.
  - `ratelimit/limiter.py`:
    - `Limiter` with `EVALSHA`, falling back to `SCRIPT LOAD`
    - keys `rl:{algo}:{scope}:{identifier}:{route}`
    - TTL = window + 10%
  - `services/ratelimit_policy.py`:
    - defaults: customer 60/min, support 300/min, admin unlimited, anonymous 30/min per IP
    - `POST /v1/auth/login` 5/min per IP, per §3.7
    - per-route overrides
    - admin overrides are stored in Redis hash `rl:policy`. Changes are audited by writing through a small DB transaction to `side_effects.record`.
  - `middleware/ratelimit.py`:
    - pure ASGI
    - resolves the route template by matching `app.routes`
    - gets the role and user_id by decoding the JWT without a DB call. Invalid or absent tokens are treated as anonymous by IP.
    - client IP comes from `scope["client"]`, or `X-Forwarded-For` only if `PAYFLOW_TRUST_PROXY=true`
    - exempts `/health`, `/ready` and `/metrics`
    - on 429: problem+json `RATE_LIMITED` with `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset` (epoch seconds). The limit headers are also sent on allowed responses.
    - Redis errors or timeouts (socket timeout 50 ms): the fail mode `open` allows the request, logs `rate_limit_degraded` at warning (deduplicated to once per 10 s), increments the metric and sets the gauge to 1. `closed` returns 503 `RATE_LIMITER_UNAVAILABLE`.
    - increments `rate_limit_rejections_total{route, role}`
  - `routers/admin.py`:
    - `GET /v1/admin/rate-limits`: admin only. Returns the effective policies plus live buckets via `SCAN rl:*` (count-limited to 500) with `HGETALL` and the remaining TTL.
    - `PUT /v1/admin/rate-limits/{role}`: admin only.
  - Tests in `tests/integration/test_ratelimit.py`:
    - a burst of 61 requests from a customer gives exactly 60 allowed, then a 429 with correct headers and `Retry-After` ≥ 1
    - login gives 429 on the 6th attempt per IP
    - admin is unlimited
    - Lua atomicity: 200 concurrent `acquire` calls against capacity 50 give exactly 50 allowed
    - Redis down (point the limiter at a dead port): fail-open serves 200, the degraded metric is incremented, and a warning is logged; the closed mode gives 503
    - every key has a TTL
    - the route label is the template, not the raw ID (cardinality)
- **Acceptance:**
  - `make test-int`
  - `make check`

### P16: Sliding window log + counter, benchmark
- **Read:** §3.7, R§3 (Redis rate limiting), R§4.6.
- **Files:**
  - `ratelimit/lua/sliding_log.lua`: ZSET. It uses `ZREMRANGEBYSCORE`, then `ZCARD`, then a conditional `ZADD`. The member is `now_us-<random>`, passed in from ARGV. The script sets `PEXPIRE`.
  - `ratelimit/lua/sliding_counter.lua`: current and previous window counters with a weighted estimate.
  - `ratelimit/limiter.py`: add an `algo` parameter. Policies get `algo ∈ {tb, swl, swc}`, and `PAYFLOW_RATE_LIMIT_ALGO` sets the default.
  - `scripts/bench_ratelimit.py`: for each algorithm, it fires a burst and a steady load against a 100/min limit with 1,000 distinct keys, and measures:
    - memory per key (`MEMORY USAGE`)
    - allowed vs the exact count (error %)
    - p50/p99 script latency
    It writes `docs/proof/ratelimit-bench.md`.
  - Tests: `tests/integration/test_sliding.py` checks exactness of the log at the boundary, the counter's error bound, and atomicity under concurrency for both.
- **Acceptance:**
  - `make test-int`
  - `uv run python scripts/bench_ratelimit.py` writes `docs/proof/ratelimit-bench.md`.
  - Add a decision entry in `docs/decisions.md` that cites the numbers.

### P17: Transactional outbox + publisher + idempotent consumer
- **Read:** §3.6, §4.3 (request_id propagation), R§3 (Postgres queue primitives).
- **Migration `0006_outbox`:**
  - `outbox_events`: id uuid pk, event_type, aggregate_type, aggregate_id, payload jsonb, request_id, created_at, available_at, attempts int, last_error text null, sent_at null, claimed_at null. Partial index on `(available_at) WHERE sent_at IS NULL`.
  - `consumed_events`: event_id uuid pk, consumer text, processed_at. This is the consumer's dedupe table.
- **Files:**
  - `models/outbox.py`
  - the migration
  - `repositories/outbox.py`
  - `services/outbox.py`:
    - `enqueue(conn, change)` is called from `side_effects.record` when `event_type` is set. The events are `wallet.created`, `transaction.posted`, `transaction.failed` and `transaction.reversed`.
    - `claim_batch(n)`: `UPDATE outbox_events SET claimed_at=now(), attempts=attempts+1 WHERE id IN (SELECT id FROM outbox_events WHERE sent_at IS NULL AND available_at<=now() AND (claimed_at IS NULL OR claimed_at < now()-interval '30 s') ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT :n) RETURNING *`
    - `publish(batch)` calls the consumer. On success, set `sent_at`. On error, set `last_error` and `available_at = now() + backoff(attempts)`, capped at 5 minutes.
    - Delivery is at-least-once (stated).
  - `workers/outbox.py`:
    - `run_once()`
    - the consumer `FakeNotifier`: in one transaction it inserts into `consumed_events` with ON CONFLICT DO NOTHING; if it inserted, it logs `notification_sent` with the event's `request_id`. Duplicates are logged `duplicate_skipped`.
    - if `PAYFLOW_WEBHOOK_URL` is set, it also POSTs via httpx with the header `Idempotency-Key: <event_id>`
  - Fault point `outbox.after_claim`.
  - Set the `outbox_pending_events` gauge.
  - Tests in `tests/integration/test_outbox.py`:
    - a transfer creates exactly one event in the same transaction; a rolled-back transfer creates none
    - two concurrent `run_once` publishers process every event exactly once in `sent_at` terms
    - a crash after claim followed by a reclaim delivers twice, and the consumer dedupes it (`consumed_events` count = 1)
    - `request_id` is propagated
- **Acceptance:**
  - `make test-int`
  - `make drift`

### P18: Worker process: loops, rate-limit flush, graceful shutdown
- **Read:** §2.2 (RateLimitMetric), §3.7 (write-back), §9 (graceful shutdown).
- **Migration `0007_rate_limit_metrics`:** `rate_limit_metrics` with id, window_start, route, role, allowed bigint, rejected bigint, and UNIQUE(window_start, route, role).
- **Files:**
  - the migration
  - `models/ratelimit.py`
  - `ratelimit/limiter.py`: add the aggregate counters `HINCRBY rl:agg:{minute}` with field `route|role|allowed/rejected` and a TTL of 2 h. This is one extra command, pipelined, still with no DB write on the hot path.
  - `workers/rl_flush.py`: for each closed minute, it does `HGETALL` and then `RENAME` to `rl:agg:{minute}:flushing` (atomic handoff), and upserts into the DB with `ON CONFLICT ... DO UPDATE SET allowed = rate_limit_metrics.allowed + EXCLUDED.allowed`. It deletes the key after commit.
  - `workers/reconcile.py`: runs reconciliation every `PAYFLOW_WORKER_RECONCILE_INTERVAL_S`, and at startup if `PAYFLOW_WORKER_RECONCILE_ON_START`. On drift it logs at error and sets the gauge.
  - `workers/sweeper.py`: idempotency sweep and purge.
  - `workers/__main__.py`:
    - asyncio runner with one task per loop and independent intervals
    - a SIGTERM/SIGINT handler sets the stop event, and each loop finishes its current batch and exits
    - a hard timeout of `PAYFLOW_WORKER_SHUTDOWN_TIMEOUT_S` (20)
    - it closes the pools
    - it exposes metrics on `:9101`
  - Tests in `tests/integration/test_worker.py`:
    - each loop's `run_once`
    - the subprocess worker gets SIGTERM during a batch; the batch completes (events are marked sent) and the exit code is 0
    - flush correctness with concurrent increments
- **Acceptance:**
  - `make test-int`
  - `uv run python -m payflow.workers` starts and stops cleanly on Ctrl-C against the dev deps.

### P19: Docker image, full compose, seed, API graceful shutdown, smoke test
- **Read:** §9, §1 (containers).
- **Files:**
  - `Dockerfile`:
    - multi-stage; the build stage is `ghcr.io/astral-sh/uv:python3.12-bookworm-slim` or `python:3.12-slim` with uv copied in
    - `uv sync --frozen --no-dev`
    - non-root user
    - `CMD uvicorn payflow.main:create_app --factory --host 0.0.0.0 --port 8080 --timeout-graceful-shutdown 20`
  - `compose.yaml`: add
    - `migrate` (one-shot: `alembic upgrade head && python -m payflow.cli seed`, as migrator)
    - `api` (depends on migrate completing successfully, healthcheck `/ready`, `stop_grace_period: 30s`, port `127.0.0.1:8080`)
    - `worker` (stop_grace_period 30s)
    - Use `.env` defaults that work with no edits.
  - `cli.py seed`: idempotent. It creates the system wallets and:
    - `admin@payflow.dev` (admin)
    - `support@payflow.dev` (support)
    - `alice@payflow.dev` and `bob@payflow.dev` (customers)
    - one INR wallet each for Alice and Bob, funded with 100,000 and 50,000 through real top-ups so the ledger is balanced
    - demo passwords in `.env.example`, printed by `make demo`
  - `main.py` lifespan: on shutdown, dispose of the engine and close Redis.
  - `scripts/smoke.sh`:
    - curl login
    - topup and transfer with an Idempotency-Key
    - GET the wallet transactions
    - reconcile ok
    - `/ready` 200
  - Makefile targets:
    - `up`: `docker compose up -d --build --wait`, in the background with logs, writing `logs/up.log` and `logs/up.done`
    - `down`
    - `smoke`
- **Acceptance:**
  - `make up`: check `logs/up.done` once.
  - `make smoke` exits 0.
  - `docker compose stop api` exits 0 within the grace period.
  - `docker compose down -v && make up` works again.
  - Note the image size in the build log.

### P20: Hypothesis RuleBasedStateMachine
- **Read:** §7.2, R§3 (Hypothesis), R§4.2.
- **Files:**
  - `tests/property/test_ledger_state_machine.py`:
    - `RuleBasedStateMachine` with `Bundle("wallets")` and `Bundle("posted_txns")`
    - rules: `create_wallet`, `topup(amount 1..10^6)`, `transfer(any two wallets, any amount including > balance)`, `reverse(posted txn)`, `retry_with_same_key(previous request)`, `retry_with_same_key_different_payload`
    - a pure Python model tracks the expected balances, the expected status per transaction, and the key to response mapping
    - `@invariant`s after every step: I1 to I6 via `tests/support/invariants.py`, model balances equal API balances, and replayed responses are identical
    - preconditions guard empty bundles
    - drives the in-process HTTP client so it runs through the full stack
    - Settings profiles in `tests/conftest.py`: `ci` (max_examples=40, stateful_step_count=30, deadline=None) and `dev` (200/50), selected by `HYPOTHESIS_PROFILE`.
    - DB reset per example: in `teardown`, truncate through the migrator. Async: wrap the calls with a dedicated event loop runner helper, documented in the file.
  - `tests/property/test_money_props.py`: Money arithmetic properties (pure, unit-level).
  - Makefile: `test-property`.
- **Acceptance:**
  - `make test-property` passes with the `ci` profile.
  - Record the example count and time in the build log.
  - Prove the suite has teeth: temporarily break `apply_delta` on a scratch branch or with a monkeypatch test (`test_state_machine_catches_bug`, which uses a fixture to sabotage projection updates and expects failure). Keep the monkeypatch test, not the branch.

### P21: Seeded fault injector + Jepsen-style history checker
- **Read:** R§3 (DST, Jepsen), R§4.3, R§4.4.
- **Files:**
  - `tests/history/model.py`: the `Op` dataclass, with `process`, `type ∈ {invoke, ok, fail, info}`, `f ∈ {transfer, read}`, `value`, `idem_key`, `time_ns`, `error_code`. JSONL read and write.
  - `tests/history/checker.py`: pure, with no DB at check time. It takes the history plus a final-state snapshot (balances, transactions by idem key, from the DB) and checks:
    - **lost writes**: every `ok` transfer is posted exactly once
    - **phantom writes**: every definite `fail` (4xx) is not posted
    - **duplicates**: each `info` (indeterminate: timeout, connection drop, 5xx, injected crash) resolves to 0 or 1 postings, never more
    - **conservation**: final balances = initial + Σ(resolved posted transfers), and the total is unchanged
    - **non-negative reads**: every `read` op value ≥ 0
    - **projection equals truth**: the reconcile report is ok
    It outputs a verdict JSON with counts per op type and the violations.
  - `tests/history/runner.py`: `run(seed, n_clients=16, n_ops=500, faults=...)`.
    - `random.Random(seed)` drives the op choice, wallets, amounts, delays, and the client-side timeouts (some aggressive, e.g. 50 ms, to create `info` ops).
    - It uses httpx against a **subprocess uvicorn** (reuse the `tests/crash` fixture) started with `PAYFLOW_FAULTS` derived from the seed, e.g. `ledger.after_lock=delay:30@0.2,ledger.before_commit=raise@0.03,ledger.after_commit=crash@0.005`, with `PAYFLOW_FAULT_SEED=seed`.
    - A supervisor restarts the server when it crashes.
    - After the ops, it sweeps and resolves the `info` ops by retrying each with its key until it gets a definite answer. The retries are recorded in the history as well.
    - It writes `logs/history-<seed>.jsonl` and the verdict.
    - On failure it prints `REPRO: make verify SEEDS=<seed>`.
  - `tests/history/test_checker_unit.py`: hand-made histories. A clean one passes. A doubled posting, a lost ok, a phantom write and a negative read are each detected. This proves the checker itself has teeth.
  - `tests/history/test_history.py`: runs 3 seeds (from `VERIFY_SEEDS`, default `1,2,3`) and asserts the verdict is ok.
  - Makefile `verify`:
    - `SEEDS ?= 1 2 3 4 5`, one run per seed
    - writes `docs/proof/history-verdicts.md` (table: seed, ops, ok/fail/info counts, crashes, violations)
    - runs in the background with `logs/verify.log` and `logs/verify.done`
- **Acceptance:**
  - `uv run pytest tests/history/test_checker_unit.py`
  - `make verify SEEDS="1 2 3 4 5"` gives every verdict ok.
  - The proof file is committed.

### P22: k6 load test + measured optimization
- **Read:** §4.2, §11 item 6.
- **Files:**
  - `loadtest/seed_volume.py`: creates 50 users and wallets plus about 300,000 ledger entries (150k transfers), by bulk-inserting balanced pairs as migrator with COPY. It then runs reconcile so the bulk data is still valid (I1 to I4 ok). Use a deterministic seed.
  - `loadtest/k6/wallet_history.js`:
    - mix: 70% `GET /v1/wallets/{id}/transactions` (first page plus 2 follow-ups), 30% transfers with unique Idempotency-Keys
    - 50 VUs for 60 s
    - thresholds recorded, not enforced
    - output with `--summary-export`
    - tokens pre-fetched in `setup()`
    - the rate limit raised for the load user via the admin PUT in setup, or `PAYFLOW_RATE_LIMIT_FAIL_MODE`, unaffected
  - `compose.yaml`: profile `load`, a `k6` service that mounts `loadtest/`.
  - Makefile `load`:
    - `make load NAME=before` runs in the background and writes `docs/proof/k6-<NAME>.json` and `.txt`, plus `logs/load-<NAME>.log` and `.done`
    - it records `git rev-parse HEAD` into the output
  - Procedure:
    1. `make up`, then seed the volume, then `make load NAME=before`, then capture `EXPLAIN (ANALYZE, BUFFERS)` of the listing query into `docs/proof/explain-before.txt`.
    2. Add the migration `0008_ledger_wallet_keyset_idx`: `CREATE INDEX CONCURRENTLY ix_ledger_entries_wallet_created_id ON ledger_entries (wallet_id, created_at DESC, id DESC)`. Use alembic `autocommit_block()`, and add the index to the model too so drift stays clean. Drop the plain wallet_id index if it is now redundant, and check that the FK lookups still use the new index.
    3. Rebuild, then `make load NAME=after` and `explain-after.txt`.
  - `docs/proof/optimization.md`: a table of p50/p95/p99 and RPS for the listing route and the transfer route, before and after, with the commit hashes. It explains why: the seq scan with sort became an index range scan with a LIMIT, with the buffers numbers.
  - If the k6 image is unavailable, follow D-12.
- **Acceptance:**
  - Both k6 outputs are committed.
  - The listing route's p99 improves.
  - If it does not, record the honest numbers, investigate pool size as a second lever, and write up whichever change did improve it.
  - `make drift`
  - `make test-int`

### P23: `make demo`, tamper demo, transcript, Grafana profile
- **Read:** R§5, §11 items 3 and 4.
- **Files:**
  - `scripts/demo.py`, using httpx with plain, aligned console output and no extra deps. Against `http://127.0.0.1:8080`, it:
    1. logs in as Alice
    2. tops up 5,000
    3. transfers 2,500 to Bob, then retries with the same key to show `Idempotent-Replay: true` and an unchanged balance
    4. prints Alice's ledger page
    5. logs in as admin and runs reconcile, printing `ok, drift 0`
    6. runs audit verify, which is ok
    7. tampers: runs `docker compose exec -T postgres psql -U payflow_migrator -d payflow -c "UPDATE audit_logs SET after = jsonb_set(after,'{amount_minor}','1') WHERE seq = (SELECT max(seq)-1 FROM audit_logs)"`
    8. runs audit verify again, which reports `first_break` at that seq
    9. restores the row from the saved original
    10. prints `/metrics` excerpts (`ledger_drift_minor 0`, `transfers_total`)
    The whole run must take 60 seconds or less.
  - Makefile `demo`: `make up` (if not running), then `uv run python scripts/demo.py | tee docs/proof/demo-transcript.txt`.
  - `docker/prometheus/prometheus.yml`, which scrapes api:8080 and worker:9101.
  - `docker/grafana/provisioning/{datasources,dashboards}/*.yml`
  - `docker/grafana/dashboards/payflow.json`, with panels for:
    - RPS by route
    - p99 latency
    - `ledger_drift_minor` (big stat, expected 0)
    - rate-limit rejections
    - outbox pending
    - lock retries
  - `compose.yaml` profile `obs`: prometheus (`127.0.0.1:9090`) and grafana (`127.0.0.1:3001`, anonymous viewer).
- **Acceptance:**
  - `make demo` exits 0, and the transcript is committed.
  - `docker compose --profile obs up -d` gives a healthy Grafana, and `curl 127.0.0.1:3001/api/health` returns ok. If the images cannot be pulled, mark that part BLOCKED and keep the rest.

### P24: CI workflow, `make ci`, coverage
- **Read:** §8, §7.4.
- **Files:**
  - `.github/workflows/ci.yml` with jobs in the §8 order:
    1. ruff
    2. mypy
    3. import-linter
    4. a drift check with postgres and redis services (which run `01-roles.sql` through a setup step)
    5. unit tests
    6. integration + concurrency + crash tests
    7. reconcile assertion
    8. `make verify SEEDS="1 2 3"`
    9. docker build
    Pin the actions by major version. It is never run or pushed; say so in the README.
  - Makefile `ci`: runs the same sequence locally, stopping on the first failure, in the background with `logs/ci.log` and `logs/ci.done`.
  - `pyproject.toml`: coverage config. `make coverage` runs the unit and integration tests with `--cov=payflow.services --cov-report=term`. Write the number to `docs/proof/coverage.txt`.
  - Tighten mypy: strict on `payflow.core` and `payflow.services`, and fix any errors.
  - Fix gaps: add `tests/unit/test_architecture.py`, which asserts `lint-imports` passes and that no `float(` appears in `services/`, `repositories/` or `core/money.py`.
- **Acceptance:**
  - `make ci` is green: check `logs/ci.done` and the exit status in the log.
  - The coverage file is committed.
  - Validate the workflow YAML with `uv run python -c "import yaml,sys; yaml.safe_load(open('.github/workflows/ci.yml'))"`, using pyyaml as a dev dep if needed.

### P25: README, design doc, final polish
- **Read:** §0, §11, R§5. Also all `docs/proof/*`, `docs/decisions.md`, `docs/failure-modes.md` and `docs/build-log.md`.
- **Files:**
  - `README.md`, in the §11 structure. The first screen holds:
    - the pitch
    - the "How correctness is proven" block, quoting the real outputs: the reconcile JSON excerpt, the concurrency suite counts and wall time, the history verdict table, the crash test list, and the Hypothesis profile
    - `make demo`
    Then:
    - the architecture diagram (Mermaid)
    - the quickstart (`make setup && make up && make demo`)
    - one paragraph per feature (§11 item 5, plus the idempotency race fix and the history checker)
    - the load-test results, linking the raw k6 files
    - the rate-limit benchmark
    - the trade-offs
    - "Scale to 100x"
    - "What I'd do next" (section 2.2)
    - "How AI tools were used", specific and honest: built by Claude agents from this plan. The plan, the invariants and the design decisions are recorded in `docs/decisions.md`. Do not claim hand-written work. The owner edits this section.
  - `docs/design.md` (about 1,500 words) covers:
    - the invariants table (I1 to I7, where each is enforced and where each is checked)
    - the failure-mode summary (link)
    - lock ordering
    - the idempotency flow sequence diagram
    - the audit chain format
    - the outbox
    - the rate-limit design
  - `.env.example`: final review.
  - `AGENTS.md`: update the command list to match reality.
- **Acceptance:**
  - Every command in the README is run once and works.
  - All links resolve to files that exist: check with a small grep of the relative links plus `test -e`.
  - `make check`
  - `git tag phase/P25`

---

## 4. Global conventions (every builder follows these)

### 4.1 Phase protocol
1. Read `AGENTS.md`, sections 4 and 5 of this plan, and **only your phase** in section 3. Read the spec sections your phase lists. Look at earlier code only with `grep` or targeted reads.
2. Start from a clean tree. `git status --porcelain` must be empty, and the previous phase tag must exist (`git tag -l 'phase/*'`). If the previous phase is missing or PARTIAL, read its build-log follow-ups first.
3. Implement. Tests go in alongside the code, in the same commit.
4. Run `make check`. Also run `make test-int` if the phase touches the DB or Redis, `make drift` if it adds a migration, and the phase's acceptance commands. All of them must pass.
5. Append to `docs/build-log.md`:
   ```
   ## PNN — <title> — DONE | PARTIAL | BLOCKED
   - Date / commit: <date> / <short sha after commit, fill on next phase if needed>
   - Built: <bullets>
   - Acceptance: <each command, pass/fail, key numbers such as wall time>
   - Deviations & decisions: <what and why; add D-xx to docs/decisions.md if architectural>
   - Follow-ups: <for later phases>
   ```
6. Commit with Conventional Commits (4.6), then `git tag phase/PNN`. Tag PARTIAL phases too, and note what is missing.
7. **Two honest attempts.** If something still fails after two real attempts:
   - Choose the simplest approach that complies with the spec, record it as a deviation, and continue.
   - Never delete, skip or weaken an existing test or invariant to get green. An `xfail` is allowed only for a new flaky control test, with `strict=False`, a reason, and a build-log entry.
   - If an environmental problem (Docker image pull, port in use) blocks a step, mark the step BLOCKED with the exact error and finish the rest of the phase.
8. Stay in scope. Do not start the next phase. Touch earlier phases' code only where your phase requires it, and keep their tests green.
9. Never add a git remote, never push, never create a GitHub repo.

### 4.2 Commands
| Purpose | Command |
|---|---|
| First setup | `make setup` |
| Start deps (pg 54330, redis 63790) | `make deps-up` / `make deps-down` |
| Lint, format check, types, layers, unit | `make check` |
| Format | `make fmt` (`ruff format` + `ruff check --fix`) |
| Integration (incl. crash) | `make test-int` (runs `deps-up`, uses DB `payflow_test`, Redis db 15) |
| Concurrency + reconcile assertion | `make test-concurrency` |
| Hypothesis | `make test-property` (`HYPOTHESIS_PROFILE=ci` default) |
| History checker | `make verify SEEDS="1 2 3"` |
| Migrations | `make migrate` (dev DB); new revision: `uv run alembic revision --autogenerate --rev-id 000N -m "<name>"`, then hand-edit |
| Drift | `make drift` |
| Full stack | `make up` / `make down` / `make smoke` / `make demo` |
| Load | `make load NAME=before|after` |
| All CI steps | `make ci` |

- Add dependencies only with `uv add` or `uv add --dev`, and commit `uv.lock`. Justify any new runtime dependency in the build log.
- Long jobs (Docker builds, `make up`, `make load`, `make verify`, `make ci`, or anything expected to take over 2 minutes) run in the background:
  `nohup <cmd> > logs/<name>.log 2>&1; echo $? > logs/<name>.done &`
  Check the `.done` file once when you expect it to be finished. **Never write sleep-poll loops.**
- Node is not needed. If ever required, run `source ~/.nvm/nvm.sh` first.

### 4.3 Code style
- Python 3.12. Full type hints. Format and lint with ruff (line length 100). mypy must pass, strict on `core` and `services`.
- Async everywhere on the request path. SQLAlchemy 2.0 typed `Mapped[...]` models. Use **Core statements** in `services/ledger.py` and the ledger and reconciliation repositories.
- Money:
  - `int` minor units only, `BIGINT` in the DB, never float or Decimal
  - JSON fields are named `amount_minor` and `currency`
  - only `core/money.py` constructs `Money`
- IDs and time:
  - IDs are UUID4 (`uuid.uuid4()` in Python) except `ledger_entries.id` (bigint identity) and `audit_logs.seq`
  - timestamps are `timestamptz`, created via `core/clock.utcnow()`
- Pydantic v2 schemas. Request models use `extra="forbid"`. `amount_minor: int = Field(gt=0, le=10**12)`.
- Errors:
  - only through `AppError(ErrorCode.X, detail)`
  - never `HTTPException` in routers
  - no bare `except`
  - catch DB errors by SQLSTATE (`exc.orig.sqlstate` through asyncpg)
- Routers are thin: parse, call the service, serialise. Authorisation is only via `core/authz.require(...)`. No `role ==` checks outside `core/authz.py`.
- Logging: structlog only. Never log tokens, passwords, raw emails or full request bodies.
- Config is only in `core/config.py`. `.env.example` lists every variable (4.4).
- Migrations:
  - they are the only schema source; never `create_all` outside tests' scratch helpers
  - every migration has a `downgrade()`
  - raw SQL (`op.execute`) is fine for triggers, grants and revokes

### 4.4 Environment variables (P00 creates `.env.example`; later phases append)
| Variable | Default (dev) |
|---|---|
| `PAYFLOW_ENV` | `development` (`test`, `production`) |
| `PAYFLOW_DATABASE_URL` | `postgresql+asyncpg://payflow_app:payflow_app@127.0.0.1:54330/payflow` |
| `PAYFLOW_MIGRATOR_DATABASE_URL` | `postgresql+psycopg://payflow_migrator:payflow_migrator@127.0.0.1:54330/payflow` |
| `PAYFLOW_REDIS_URL` | `redis://127.0.0.1:63790/0` |
| `PAYFLOW_JWT_SECRET` | dev placeholder of at least 32 characters; refused in production if default |
| `PAYFLOW_JWT_ACCESS_TTL_S` / `PAYFLOW_JWT_REFRESH_TTL_S` | `900` / `1209600` |
| `PAYFLOW_ARGON2_TIME_COST` / `PAYFLOW_ARGON2_MEMORY_KIB` | `3` / `65536` (tests: `1` / `8192`) |
| `PAYFLOW_CURRENCIES` | `INR,USD,EUR` |
| `PAYFLOW_DB_POOL_SIZE` / `PAYFLOW_DB_MAX_OVERFLOW` | `10` / `20` |
| `PAYFLOW_LOCK_TIMEOUT_MS` | `3000` |
| `PAYFLOW_TX_MAX_RETRIES` | `3` |
| `PAYFLOW_IDEMPOTENCY_TTL_S` / `PAYFLOW_IDEMPOTENCY_STALE_AFTER_S` | `86400` / `60` |
| `PAYFLOW_RATE_LIMIT_FAIL_MODE` | `open` |
| `PAYFLOW_RATE_LIMIT_ALGO` | `tb` |
| `PAYFLOW_TRUST_PROXY` | `false` |
| `PAYFLOW_LOGIN_IP_LIMIT_PER_MIN` | `5` |
| `PAYFLOW_LOGIN_LOCKOUT_THRESHOLD` / `PAYFLOW_LOGIN_LOCKOUT_S` | `5` / `900` |
| `PAYFLOW_LOG_LEVEL` / `PAYFLOW_LOG_JSON` | `INFO` / `true` |
| `PAYFLOW_FAULTS` / `PAYFLOW_FAULT_SEED` | empty / `0` |
| `PAYFLOW_WORKER_OUTBOX_INTERVAL_S` | `1` |
| `PAYFLOW_WORKER_RECONCILE_INTERVAL_S` / `PAYFLOW_WORKER_RECONCILE_ON_START` | `86400` / `true` |
| `PAYFLOW_WORKER_SWEEP_INTERVAL_S` / `PAYFLOW_WORKER_RL_FLUSH_INTERVAL_S` | `15` / `30` |
| `PAYFLOW_WORKER_SHUTDOWN_TIMEOUT_S` | `20` |
| `PAYFLOW_WEBHOOK_URL` | empty (log-only consumer) |

Ports: Postgres `127.0.0.1:54330`, Redis `127.0.0.1:63790`, API `127.0.0.1:8080`, worker metrics `9101`, Prometheus `9090`, Grafana `3001`. These avoid Retrivex's 54329 and 3000.

### 4.5 Test strategy
- `tests/unit`: pure, with no Docker. Part of `make check`.
- `tests/integration`, `concurrency`, `property`, `history`, `crash`: these use real Postgres and Redis from compose and are auto-marked `int`. They run serially (no xdist) because they share one test DB.
- Shared invariant assertions come only from `tests/support/invariants.py`, which wraps `repositories/reconciliation.py`. Every suite that moves money ends with `assert_all_invariants`.
- Seeds:
  - every randomised test takes its seed from `PAYFLOW_TEST_SEED` (default fixed) and prints it on failure
  - Hypothesis keeps its own database in `.hypothesis/` (gitignored)
- Teeth: each correctness tool (reconcile, the state machine, the history checker, audit verify) has at least one test proving it **detects** a planted bug.
- Coverage is reported for `payflow.services` only (§7.4). No global target.
- Never weaken tests (4.1.7).

### 4.6 Commits and error codes
- Conventional Commits: `feat(ledger): ...`, `test(concurrency): ...`, `chore(scaffold): ...`, `docs: ...`. The scope is the main area touched. One phase gives one or more commits, and the last commit of the phase is followed by `git tag phase/PNN`.
- Every commit body ends with:
  ```

  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  ```
- Local commits only. No remote, no push.
- Error catalogue (`core/errors.py`). The codes are an API contract: never rename them, only add.

  | Code | HTTP |
  |---|---|
  | `VALIDATION_FAILED` | 422 |
  | `AMOUNT_INVALID` | 422 |
  | `CURRENCY_UNSUPPORTED` | 422 |
  | `CURRENCY_MISMATCH` | 422 |
  | `SAME_WALLET_TRANSFER` | 422 |
  | `WALLET_INSUFFICIENT_FUNDS` | 422 |
  | `CURSOR_INVALID` | 422 |
  | `IDEMPOTENCY_KEY_REUSED` | 422 |
  | `IDEMPOTENCY_KEY_MISSING` | 400 |
  | `AUTH_INVALID_CREDENTIALS` | 401 |
  | `AUTH_TOKEN_INVALID` | 401 |
  | `AUTH_TOKEN_EXPIRED` | 401 |
  | `AUTH_REFRESH_REUSED` | 401 |
  | `AUTH_ACCOUNT_LOCKED` | 423 |
  | `FORBIDDEN` | 403 |
  | `RESOURCE_NOT_FOUND` | 404 |
  | `WALLET_ALREADY_EXISTS` | 409 |
  | `EMAIL_ALREADY_REGISTERED` | 409 |
  | `TRANSACTION_ILLEGAL_TRANSITION` | 409 |
  | `IDEMPOTENCY_IN_PROGRESS` | 409 (+`Retry-After`) |
  | `RATE_LIMITED` | 429 |
  | `LOCK_TIMEOUT` | 503 (+`Retry-After`) |
  | `CONCURRENCY_RETRY_EXHAUSTED` | 503 |
  | `RATE_LIMITER_UNAVAILABLE` | 503 |
  | `DEPENDENCY_UNAVAILABLE` | 503 |
  | `INTERNAL_ERROR` | 500 |

---

## 5. Decisions and risks

### 5.1 Decisions (copy into `docs/decisions.md` in P00)
- **D-01: Stack as the spec says** (FastAPI, PG16, SQLAlchemy 2, Alembic, Redis 7, Pydantic v2, structlog, prometheus-client). It matches typical backend job descriptions, and the spec names it. uv for packaging.
- **D-02: `src/payflow/` package** instead of `app/`. The subfolders match §6 exactly. The `src/` layout avoids import-path accidents in tests.
- **D-03: Real Postgres and Redis from compose for tests, not testcontainers.** The deps are pinned on fixed loopback ports and are faster and more deterministic for overnight agents. A single `payflow_test` DB is recreated once per session. Trade-off: the tests need `make deps-up`, which `make test-int` does automatically. The README notes this deviation.
- **D-04: Two DB roles.** `payflow_migrator` owns the schema and runs Alembic; `payflow_app` is the runtime role. App privileges come from default privileges plus per-table REVOKEs on `ledger_entries` and `audit_logs`. Test cleanup and tamper demos use the migrator.
- **D-05: Idempotency race fix (from R§6.1).**
  - `begin` is its own committed insert, as the spec says.
  - Completion happens **inside the business transaction**, so "posted" and "key completed" are atomic.
  - `transactions.idempotency_key_id UNIQUE` is a DB backstop.
  - The stale sweeper is then safe: `in_progress` past `stale_after` means the business work never committed. The sweeper also double-checks for a linked transaction.
  - Deterministic 4xx outcomes are stored and replayed (Stripe v1); 5xx and unexpected errors mark the key `failed` so it can be retried.
  - Proven by the P10 crash test and the P21 history checker.
- **D-06: System funding wallets.** One `kind='system'` wallet per currency is allowed to go negative. The non-negative CHECK becomes `kind='system' OR balance_minor >= 0`. This is the only way a top-up can be balanced (§3.1) while §2.3 holds for user wallets. Risk: the system wallet is a hot row under heavy top-up load. It is documented in "Scale to 100x" (sharded funding accounts).
- **D-07: One global audit hash chain with a dense `seq`**, instead of per-entity chains. A global chain also detects deleted rows (a seq gap) and reordering, which per-entity chains with mostly single-row entities cannot. It is serialised by a transaction-scoped advisory lock taken last before commit. The cost is measured in P08/P11 wall time, and this is a stated trade-off.
- **D-08: State machine resolution.** The spec text says the original "stays posted", but its diagram shows `posted → reversed`. Choice: follow the diagram. The original's `status` becomes `reversed` and `reversed_by` is set. Entries are never touched, which is the actual point of §3.2. A reversal transaction cannot itself be reversed (409). Failed attempts are persisted as `failed` transactions without entries, which gives `pending → failed` real meaning.
- **D-09: Rate limiter clock.** It uses Redis `TIME` inside Lua, so there is no client clock skew. Routes are identified by their template, not the raw path (cardinality). Fail-open is the default.
- **D-10: Reconciliation** runs in a `REPEATABLE READ READ ONLY` snapshot so it is consistent while transfers are running. The endpoint always returns 200 with `ok` in the body. The CLI exits 1 on any violation, and the drift gauge is set.
- **D-11: Account lockout returns 423** (`AUTH_ACCOUNT_LOCKED`), distinct from the per-IP 429. An unknown email takes an equal-cost path, so accounts cannot be enumerated.
- **D-12: k6 through the Docker image `grafana/k6`.** If the image cannot be pulled offline, fall back to `loadtest/loadgen.py` (httpx async, the same mix, reporting p50/p95/p99 and RPS), and record it as a deviation.
- **D-13: The measured optimization is the composite keyset index** `(wallet_id, created_at DESC, id DESC)` on `ledger_entries`. The P04 schema deliberately ships only `wallet_id` and `transaction_id` indexes, so the P22 before/after is a real measurement on about 300k rows. The README states this honestly as "found by measurement under load" with the EXPLAIN output. The secondary lever, if needed, is pool sizing.
- **D-14: Deferred.** TLA+, the live deployment, CDC, and multi-currency (section 2.2).
- **D-15: The CI workflow is authored but never executed remotely.** `make ci` mirrors it exactly, and the README says so.
- **D-16: The fault-injection hooks ship in production code** but are inert unless `PAYFLOW_FAULTS` is set. The app refuses to boot with faults set when `PAYFLOW_ENV=production`.

### 5.2 Risks and mitigations
| Risk | Mitigation |
|---|---|
| Flaky concurrency or crash tests (timing) | Seeded randomness, generous timeouts, and the acceptance requirement of 3 consecutive passes (P08). Control tests may be `xfail(strict=False)` with a log entry. The core invariant tests are never xfailed. |
| asyncpg and pytest-asyncio event-loop mismatch | Session-scoped loop (`asyncio_default_fixture_loop_scope="session"`); one engine per session; dispose of it at teardown. |
| Hypothesis stateful tests plus async plus DB are slow | The `ci` profile is small (40×30). Per-example truncate through one migrator connection. Drive through the in-process ASGI client. |
| Deferred constraint trigger cost on bulk seed | `loadtest/seed_volume.py` inserts balanced pairs per transaction in COPY batches inside large transactions. The trigger still validates them. If it is too slow, the seed runs as migrator with `session_replication_role=replica`, then runs reconcile to prove validity. Record this as a deviation. |
| Global audit lock reduces throughput | It is measured. If the P22 transfer p99 is dominated by it, document this. Sharded chains are a "next step". Correctness is not traded away. |
| Docker image pulls fail offline | `make setup` pre-pulls in P00. Phases mark the affected step BLOCKED and continue (4.1.7). |
| Port conflicts with other local projects | Unusual loopback ports (section 4.4). P00 checks `ss -ltn` and records any conflict. |
| Subprocess server tests leak processes | The fixture kills the process group in its finaliser, and `tests/crash/conftest.py` asserts the port is freed. |
| Scope creep from a large spec | Strict phase boundaries. Section 2.3 is the minimum cut, and the deferred list is explicit. |
| Builder agent runs out of context | Each phase is about 10 files or fewer. Read only your phase, and grep rather than reading whole trees. If a phase would exceed this, split it into PNNa and PNNb with the same tag convention, and log the split. |
