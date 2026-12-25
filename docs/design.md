# PayFlow design

This describes what the code does. Why each choice was made is in [decisions.md](decisions.md).
Nothing here is a measured result.

## Shape

Routers handle HTTP only. Services hold the rules and open transactions. Repositories hold the SQL
and return dataclasses. `core` holds configuration, database access, errors, money and security.
The API and the worker are two processes from one image. PostgreSQL holds all durable state. Redis
holds only state that may be lost: rate limit buckets and policy overrides, login failure counts
and the logout denylist.

The application connects as `payflow_app`. Migrations run as `payflow_migrator`, which owns the
schema. `payflow_app` cannot update, delete or truncate `ledger_entries` or `audit_logs`, and
cannot delete or truncate `wallets` or `transactions`. A trigger also refuses any change to a
transaction except its status fields.

## Data model

A **wallet** belongs to one user in one currency, or is the system wallet of a currency. A
**transaction** is one movement: a top-up, a transfer or a reversal. A **ledger entry** is one
signed amount on one wallet. A composite foreign key forces an entry to carry the currency of its
wallet. `balance_minor` on the wallet is a cached sum of the entries; the entries are the truth.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> posted
    pending --> failed
    posted --> reversed
```

`pending` is only visible inside the writing transaction. A transfer refused for lack of funds is
stored afterwards as `failed`, with no entries.

## Invariants

| | Invariant | Enforced by | Checked by |
|---|---|---|---|
| I1 | The entries of each currency sum to zero | Deferred trigger `ledger_txn_balanced` at commit | Reconciliation |
| I2 | No user wallet is negative | `CHECK` on `wallets`; funds check under the row lock | Reconciliation |
| I3 | Each balance equals the sum of its entries | Entries and balance written in one transaction, under the row lock | Reconciliation, `ledger_drift_minor` |
| I4 | `posted` and `reversed` transactions have two or more balanced entries; `pending` and `failed` have none | Trigger (balance); the service writes entries only on posting | Reconciliation |
| I5 | One idempotency key posts at most one transaction | Unique `transactions.idempotency_key_id`; completion in the same transaction | Reconciliation |
| I6 | A reversal negates its original, once, and the two link to each other | Row lock on the original; unique `reverses_transaction_id`; checks | Reconciliation |
| I7 | The audit chain is unbroken | Advisory lock, no update or delete grant | Audit verification |

Reconciliation runs I1 to I6 in one `REPEATABLE READ READ ONLY` transaction, so transfers that are
running cannot look like drift. It runs from the admin endpoint, the CLI and the worker (at start,
then daily). The endpoint answers 200 even when a check fails; read `ok`. The CLI exits 1.

## A money movement

One `READ COMMITTED` transaction:

1. Set `lock_timeout`.
2. Read the wallets; check ownership and currency.
3. Lock the wallet rows.
4. Check funds against the locked balances.
5. Insert the transaction and its entries, apply the balance changes, set `posted`.
6. Complete the idempotency key with the response body.
7. Write the outbox event and the audit row.
8. Commit.

## Lock ordering

Two transfers in opposite directions deadlock if each locks its own source first. Every movement
therefore locks wallet rows in ascending id order. A reversal first locks the original transaction
row, which makes a second reversal wait and then see `reversed`, and then locks the wallets in the
same order. Recording a failed transfer locks both wallets too, because its foreign keys would
otherwise lock them in an arbitrary order.

The audit append takes one global advisory lock. It is taken last, so it is held only until the
commit and never while waiting for a wallet.

If PostgreSQL still reports a deadlock or serialisation failure, the whole transaction is run again,
up to `PAYFLOW_TX_MAX_RETRIES` times with growing, jittered delays, then answered with 503. A lock
timeout is not retried; it answers 503 with `Retry-After`.

## Idempotency

The fingerprint is a SHA-256 over method, route template, real path and canonical JSON body. Keys
are scoped to a user and expire after `PAYFLOW_IDEMPOTENCY_TTL_S`.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as PostgreSQL
    C->>A: POST with Idempotency-Key
    A->>D: insert key as in_progress, commit
    alt key exists
        A-->>C: stored response, or 409 in progress, or 422 other request
    else key claimed, or failed key reclaimed
        A->>D: begin, lock wallets, post entries
        A->>D: complete key, outbox, audit, commit
        A-->>C: 201
    end
```

- A deterministic 4xx is stored after the business transaction rolled back, and is replayed.
- A 5xx or unexpected error marks the key `failed`, so a retry with the same key runs again.
- A crash leaves the key `in_progress`. Because completion commits with the money, that proves
  nothing was posted. The sweeper marks such keys `failed` after
  `PAYFLOW_IDEMPOTENCY_STALE_AFTER_S`.
- Each claim carries an attempt number. A request that was so slow that its key was swept can no
  longer complete it, so its transaction rolls back.

## Audit chain

Every state change appends a row in the same transaction. `seq` is dense and assigned under the
advisory lock; a database sequence would leave gaps on rollback. The hash is SHA-256 over compact
JSON with sorted keys of: `seq`, `prev_hash`, `actor_id`, `action`, `entity_type`, `entity_id`,
`before`, `after`, `request_id` and `created_at_iso` (UTC, microseconds). The first `prev_hash` is
64 zeros. The row's `id` column is not part of the hash.

Verification reads the chain in order on one snapshot and reports the first `seq_gap`, `prev_link`
or `hash_mismatch`. It cannot detect that the newest rows were cut off, or that someone rewrote
every hash from a changed row onwards, because no hash is kept outside the database.

## Outbox

The event row commits with the change, so there is no event without a change and no change without
its event. The worker claims a batch with `FOR UPDATE SKIP LOCKED`, commits, then delivers, so no
row lock is held during a network call. A claim goes stale after 30 seconds. A failed delivery is
retried after 1, 2, 4 seconds and so on, capped at five minutes, with no attempt limit. Delivery is
at least once: the included consumer records each event id and skips repeats, and sends the id as
`Idempotency-Key` when `PAYFLOW_WEBHOOK_URL` is set.

## Rate limiting

A plain ASGI middleware, with no database access. The caller is the user from a valid access token,
otherwise the client IP. Keys use the route template, so path parameters do not create new buckets.
`/health`, `/ready` and `/metrics` are exempt.

| Caller | Default per minute |
|---|---|
| customer | 60 |
| support | 300 |
| admin | unlimited |
| anonymous | 30 |
| login, per IP | `PAYFLOW_LOGIN_IP_LIMIT_PER_MIN` (5) |

Each algorithm is one Lua script that reads the Redis clock, so clients with skewed clocks do not
matter and check-then-consume cannot race. The token bucket refills continuously. The sliding log
stores every request and is exact at a memory cost. The sliding counter estimates from the current
and previous window. Admin overrides are stored in Redis and audited.

A Redis call that fails or is too slow either lets the request through (`open`, default) or answers
503 (`closed`). Allowed and rejected counts are kept per minute in Redis and moved to
`rate_limit_metrics` by the worker.

Separately, repeated failed logins lock the account (423). Unknown emails are counted the same
way, so a lockout does not reveal whether an account exists.

## Observability

`/metrics` exposes request rate, latency and errors, transfer outcomes, replays, lock retries,
rate limit rejections and degradation, outbox backlog, sweeps, drift and audit breaks. The worker
serves its own on port 9101. Logs are JSON with a request id that also travels with outbox events.

## Failure modes

The table of crash points, the resulting database state and the covering test is in
[failure-modes.md](failure-modes.md).
