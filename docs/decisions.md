# Decisions

- **D-01: Stack as the spec says** (FastAPI, PostgreSQL 16, SQLAlchemy 2, Alembic, Redis 7,
  Pydantic v2, structlog, prometheus-client), packaged with uv.
- **D-02: `src/payflow/` layout** instead of `app/`, to avoid import-path accidents in tests.
- **D-03: Real Postgres and Redis from compose for tests**, not testcontainers. Faster and more
  deterministic; tests need `make deps-up`, which `make test-int` runs.
- **D-04: Two database roles.** `payflow_migrator` owns the schema; `payflow_app` runs the
  service with default privileges minus per-table revokes on the append-only tables.
- **D-05: Idempotency.** `begin` commits on its own; completion happens inside the business
  transaction; `transactions.idempotency_key_id` is unique as a database backstop. Deterministic
  4xx outcomes are stored and replayed; 5xx marks the key failed so it can be retried.
- **D-06: System funding wallets** (one per currency) may go negative, so a top-up can balance.
  The system wallet is a hot row under heavy top-up load.
- **D-07: One global audit hash chain with a dense `seq`**, serialised by an advisory lock taken
  last. It also detects deleted and reordered rows, at the cost of write throughput.
- **D-08: A reversed transaction moves to `reversed`** (the spec's diagram). Entries are never
  touched; a reversal cannot be reversed.
- **D-09: The rate limiter uses Redis `TIME`**, keys by route template and fails open by default.
- **D-10: Reconciliation reads one `REPEATABLE READ READ ONLY` snapshot.**
- **D-11: Account lockout returns 423**, distinct from the per-IP 429. Unknown emails are counted
  and locked in the same way, so lockout does not reveal which accounts exist.
- **D-12: k6 through the `grafana/k6` image**, with an httpx load generator as the fallback.
- **D-13: The measured optimisation is the keyset index on `ledger_entries`**, left out of the
  base schema so the before/after measurement is real.
- **D-14: Deferred:** TLA+, live deployment, CDC, multi-currency transfers.
- **D-15: The CI workflow is written but not run remotely**; `make ci` mirrors it.
- **D-16: Fault points ship in production code**, inert unless `PAYFLOW_FAULTS` is set, and
  production refuses to boot with it set.
- **D-17: The access-token denylist fails open** when Redis is down, matching the availability
  choice of D-09. A logged-out access token can then work until it expires (at most
  `PAYFLOW_JWT_ACCESS_TTL_S`). Logout itself fails with 503 if it cannot write the denylist.
  Login lockout also fails open.
- **D-18: The drift check is `alembic check`**, which compares without writing a revision file.
- **D-19: No `scripts/wait_for.py`.** `docker compose up --wait` waits on the healthchecks.
- **D-20: CI starts its dependencies with compose**, so the role init script runs as it does
  locally.
- **D-21: A failed transfer is not linked to the idempotency key.** That link means "this key
  posted money".
- **D-22: A refused reversal is not stored as `failed`**, because its unique link to the original
  would block a later reversal that could succeed.
- **D-23: Recording a failed transfer locks both wallets in sorted order first**, so its foreign
  key locks cannot deadlock with a transfer in the other direction.
- **D-24: Even admins transfer only from their own wallet**, and system wallets cannot receive
  transfers (404).
- **D-25: `payflow_app` also loses `DELETE` and `TRUNCATE` on `wallets` and `transactions`.**
- **D-26: `transfers_total` counts transfers only**, not top-ups or their reversals.
- **D-27: `seed` creates no demo users in production.**
- **D-28: The request fingerprint includes the real path**, so one key cannot replay across two
  wallets.
- **D-29: The rate limit flush renames keys before reading them**, so no increment lands in a
  hash that is being flushed.
