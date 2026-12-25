# Failure modes

What happens when something stops half way. These are the designed behaviours; the last column
names the test that exercises each one.

## A money request (top-up, transfer, reversal)

The steps are: claim the idempotency key (its own commit), then one business transaction
(lock wallets, post entries, store the response on the key, outbox event, audit row), then
answer. "Stale limit" is `PAYFLOW_IDEMPOTENCY_STALE_AFTER_S`.

| Crash at | Fault point | Database afterwards | What the client does | Test |
|---|---|---|---|---|
| Before the key claim commits | - | Nothing | Retries; runs normally | - |
| After the claim, before the business transaction | `idem.after_begin` | Key `in_progress`, no money moved | Gets 409 until the sweeper marks the key `failed`, then a retry runs | `tests/crash` |
| Holding wallet locks | `ledger.after_lock` | Rolled back; key `in_progress` | As above | `tests/crash` |
| Just before the commit | `ledger.before_commit` | Rolled back; key `in_progress` | As above | `tests/crash` |
| After the commit, before the response | `ledger.after_commit` | Posted once; key `completed` | Retries and gets the stored response | `tests/crash` |
| While storing a deterministic 4xx | `idem.before_store_error` | No money moved; key `in_progress` | As the second row | `tests/crash` |
| Audit insert fails | `audit.before_insert` | Whole business transaction rolled back | Gets 500; the key is freed for a retry | audit tests |

Why the sweeper cannot cause a double post: the posting and the key completion commit together,
and `transactions.idempotency_key_id` is unique. A request that lost its key to the sweeper
fails in `complete` and rolls back.

## Outbox and consumer

Delivery is at-least-once.

| Failure | Result | Test |
|---|---|---|
| Business transaction rolls back | No event | `test_rolled_back_transfer_writes_no_event` |
| Worker dies after claiming a batch (`outbox.after_claim`) | Events are claimable again after 30 s | `test_reclaimed_event_is_delivered_twice_and_consumed_once` |
| Worker dies after delivery, before `sent_at` | Delivered again; `consumed_events` drops the duplicate | same |
| Consumer raises | `last_error` set; retry after 1 s, 2 s, 4 s ... at most 5 min, with no attempt limit | `test_failed_delivery_backs_off` |
| Webhook accepts, then the dedupe commit fails | The webhook is called again with the same `Idempotency-Key`; the receiver must dedupe | - |
| Two workers | `FOR UPDATE SKIP LOCKED` gives them different rows | `test_two_publishers_send_every_event_once` |

A publisher that takes longer than 30 s for one batch can have its remaining events claimed by a
second worker. The consumer's dedupe table covers this.

## Redis

| Failure | `PAYFLOW_RATE_LIMIT_FAIL_MODE=open` (default) | `closed` |
|---|---|---|
| Down, or slower than 50 ms | Requests pass without limits; `rate_limit_degraded` is 1; warning at most every 10 s | 503 `RATE_LIMITER_UNAVAILABLE` |

In `open` mode an outage removes both login protections: the per-IP limit and the per-account
lockout, which is also kept in Redis. The logout denylist is skipped too, so an access token that
was logged out works until it expires. Admin policy overrides live in Redis, so a Redis that
loses its data returns every role to the defaults. Readiness (`/ready`) reports Redis down.

## Worker process

| Failure | Result |
|---|---|
| SIGTERM or SIGINT | Each loop finishes its current pass; exit 0. After `PAYFLOW_WORKER_SHUTDOWN_TIMEOUT_S` the rest is cancelled; exit 1 |
| One pass raises | Logged as `worker_loop_failed`; the loop runs again after its interval |
| Crash during a rate limit flush, before the DB commit | The `:flushing` key stays and is flushed on the next pass (within its 2 h TTL) |
| Crash after that commit, before the key delete | That minute is counted twice in `rate_limit_metrics`. These are reporting numbers, not money |
| Worker down for over 2 h | Rate limit aggregates older than that expire unflushed. Outbox events wait in Postgres |

The rate limit flush assumes a single worker. The outbox is safe with several.
