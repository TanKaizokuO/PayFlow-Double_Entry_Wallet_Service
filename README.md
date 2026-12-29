# PayFlow

A wallet service with a double-entry ledger, built with FastAPI, PostgreSQL 16 and Redis 7. Every
money movement is a pair of ledger entries that sum to zero, written in one database transaction
with its idempotency answer, its outbox event and its audit row. The point of the project is that
it can check itself: invariants are enforced by the database, re-checked by a reconciliation query,
and attacked by concurrency and crash tests.

> **Status: working.** The results below are from 25 December 2026 on one
> laptop. See [docs/build-log.md](docs/build-log.md) for what was run.

## How correctness is proven

| Check | What it does | Command | Result |
|---|---|---|---|
| Reconciliation | Invariants I1 to I6 as SQL, on one snapshot | `uv run python -m payflow.cli reconcile` | ok, drift 0 (demo) |
| Audit verification | Recomputes the hash chain | `uv run python -m payflow.cli verify-audit` | ok; finds a changed row (demo) |
| Concurrency tests | Transfer rings, opposite-direction transfers, a reader polling under load, and a control test with unsorted locks | `make test-concurrency` | 6 passed, three runs in a row |
| Crash tests | Stop a real server at named fault points and check for lost or doubled money | `make test-int` | 176 passed, integration tests included |
| Property tests | Hypothesis: random request sequences compared with a model after every step, and `Money` arithmetic | `make test-property` | 9 passed |
| History checks | A checker in `tests/history` compares what clients were told with what the ledger holds | `make verify` | 5 seeds, 3,696 events, 17 crashes, 0 violations |

The invariants and where each one is enforced are listed in [docs/design.md](docs/design.md).

## Architecture

```mermaid
flowchart LR
    client[Client] --> api[API: FastAPI]
    api --> pg[(PostgreSQL 16)]
    api --> redis[(Redis 7)]
    worker[Worker: outbox, reconcile, sweeper, rate limit flush] --> pg
    worker --> redis
    worker -. optional webhook .-> hook[Receiver]
    prom[Prometheus, profile obs] --> api
    prom --> worker
    grafana[Grafana, profile obs] --> prom
```

One API process and one worker, as in `compose.yaml`. There is no load balancer or replica.

## Quickstart

Needs Docker with Compose, `uv` and `make`.

```sh
make setup     # dependencies, .env, image pull in the background (logs/pull.done)
make demo      # builds and starts the stack, then runs scripts/demo.py
make down
```

The demo logs in as Alice, tops up, pays Bob, repeats the request with the same key, prints the
ledger, reconciles, changes one audit row as the database owner, shows that verification finds it
and restores the row. Its output goes to
[docs/proof/demo-transcript.txt](docs/proof/demo-transcript.txt).

The API listens on `127.0.0.1:8080`, with interactive docs at `/docs`. The seed creates
`admin@`, `support@`, `alice@` and `bob@payflow.dev`, all with the public password
`payflow-demo-password`, outside production only.

Dashboards: `docker compose --profile obs up -d`, then Grafana on `127.0.0.1:3001` and
Prometheus on `127.0.0.1:9090`.

## API

| Route | Who |
|---|---|
| `POST /v1/auth/register`, `login`, `refresh`, `logout` | anyone; logout needs a token |
| `POST /v1/wallets` | customer, admin |
| `GET /v1/wallets/{id}`, `GET /v1/wallets/{id}/transactions` | owner, support, admin |
| `POST /v1/wallets/{id}/topup` | owner, admin |
| `POST /v1/transactions/transfer` | from the caller's own wallet only |
| `GET /v1/transactions/{id}` | participant, support, admin |
| `POST /v1/transactions/{id}/reverse` | support, admin |
| `GET /v1/admin/audit-logs`, `.../verify` | support, admin |
| `POST /v1/admin/reconcile`, `GET /v1/admin/rate-limits`, `PUT .../{role}` | admin |
| `GET /health`, `/ready`, `/metrics` | no authentication |

Creating a wallet, top-up, transfer and reversal require an `Idempotency-Key` header. Errors are
`application/problem+json` with a stable `code`.

## Features

**Double-entry ledger.** `ledger_entries` is append-only and is the truth; a wallet balance is a
cached sum updated in the same transaction. A deferred trigger refuses a commit whose entries do
not balance. One system wallet per currency funds top-ups and is the only wallet that may be
negative. Amounts are integers in minor units.

**Idempotency.** The key is claimed by an insert in its own transaction, and completed inside the
business transaction. So "money posted" and "key completed" cannot disagree, whenever the process
dies. A sweeper frees keys that stayed in progress, and an attempt number stops a slow, swept
request from completing afterwards. A unique column on `transactions` is the backstop.

**Atomicity and lock ordering.** Wallet rows are locked in id order, with a lock timeout, and
deadlock or serialisation errors are retried with backoff.

**Audit hash chain.** Each audit row holds the SHA-256 of its content and of the previous row.
Changing, removing or reordering a row is detected; cutting off the newest rows is not.

**Rate limiting.** Token bucket, sliding log or sliding counter, each one Lua script, so check and
consume are atomic. Limits are per role and route; login is per IP. It fails open when Redis is
down, unless `PAYFLOW_RATE_LIMIT_FAIL_MODE=closed`.

**Roles and ownership.** A customer asking for someone else's wallet or transaction gets 404, not
403, so the answer does not confirm that it exists. A wrong role gets 403.

**Outbox.** Events are written with the change and published afterwards by the worker, at least
once. The included consumer drops duplicates by event id.

**Failure behaviour** at each crash point: [docs/failure-modes.md](docs/failure-modes.md).

## Load test

50 virtual users for 60 s on one laptop, 70% wallet history and 30% transfers, no failed requests:

| Setup | History requests per second | History p50 | History p99 |
|---|---|---|---|
| One API process, old index | 214 | 181 ms | 348 ms |
| One API process, new index | 230 | 162 ms | 349 ms |
| Four API processes, old index | 550 | 69 ms | 196 ms |
| Four API processes, new index | 823 | 35 ms | 139 ms |

The new index made the query 30 times faster (12.3 to 0.41 ms), yet p99 only moved once the real
limit, the single API process, was out of the way. `compose.yaml` still runs one process. All runs
and query plans: [docs/proof/optimization.md](docs/proof/optimization.md).

## Rate limit benchmark

1,000 keys, 100 requests each, then bursty traffic over three windows, compared with an exact log:

| Algorithm | p99 | Memory per key | Requests allowed against the exact count |
|---|---|---|---|
| Token bucket | 6.5 ms | 112 bytes | +38.1% |
| Sliding log | 5.6 ms | 7,247 bytes | exact |
| Sliding counter | 5.3 ms | 119 bytes | +1.5% |

From `uv run python scripts/bench_ratelimit.py --window-s 10`; details in
[docs/proof/ratelimit-bench.md](docs/proof/ratelimit-bench.md).

## Trade-offs

- **Pessimistic locks over optimistic ones.** A busy wallet waits instead of failing and retrying.
- **At-least-once over exactly-once.** Consumers must deduplicate; no distributed commit is needed.
- **Fail open over fail closed.** A Redis outage removes rate limits, login lockout and the logout
  denylist rather than the service.
- **Keyset over offset pagination.** Stable under inserts, but no jumping to page N.
- **One global audit chain.** It detects deleted rows, and serialises every audited write.

## Limits

- Transfers are within one currency. There is no conversion.
- The global audit lock and the system wallet of a currency are write hot spots.
- Someone who owns the database can rewrite the whole chain, or cut off its newest rows,
  unnoticed. The last hash is not stored anywhere else.
- The rate limit flush assumes one worker.
- There is no TLS, no deployment and no backup setup. The compose passwords are for local use.

## Scale to 100x

In the load test the single API process gave out first, so the first step is more API processes, with
a connection pooler. After that the PostgreSQL write path is the expected limit; this is not
measured. Likely steps, in order: shard the system wallet, split the audit chain, partition the ledger by month, shard by
user, post asynchronously through a queue, and serve audit and reports from read replicas.

## What I'd do next

A TLA+ model of the idempotency protocol, multi-currency with FX accounts, a CDC outbox, ledger
partitioning, distributed tracing, read replicas and a live instance.

## How AI tools were used

I wrote the [project spec](PayFlow_Project_Spec.md) and guided Claude through the build. The spec sets
the core design: balances derived from an append-only double-entry ledger, money stored as integer
minor units, and a reconciliation job that checks the result.

Claude agents wrote the code, tests and documents from that spec and [BUILD_PLAN.md](BUILD_PLAN.md).
The design decisions are recorded in [docs/decisions.md](docs/decisions.md). None of the code is
claimed as hand-written.

## Development

`make check` (lint, format, types, layers, unit tests), `make test-int`, `make test-concurrency`,
`make drift`, `make coverage`, `make ci`. The GitHub workflow in `.github/workflows/ci.yml` runs
on every push; `make ci` runs the same steps locally. Tests use the compose PostgreSQL and Redis.

## License

[Apache-2.0](LICENSE).

More of my projects: [github.com/TanKaizokuO](https://github.com/TanKaizokuO)
