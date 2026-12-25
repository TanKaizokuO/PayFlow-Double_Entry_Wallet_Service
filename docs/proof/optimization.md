# Wallet history index: before and after

**In short:** the new index makes the query 30 times cheaper. Alone it did not improve the slowest 1% of
requests, because the single API process was the limit. With four API processes the same index
gives 50% more requests per second and halves the median. Measured on 2026-12-25.

## The change

Migration `0008_ledger_wallet_keyset_idx` replaces the index on `ledger_entries (wallet_id)` with
one on `(wallet_id, created_at DESC, id DESC)`. The history query filters on the wallet, orders by
`(created_at, id)` and takes one page. The expectation is that the new index returns one page in
order without sorting all entries of the wallet. The plans below have to confirm or refute it.

## How to measure

Both runs use one commit. Only the schema revision differs.

```sh
make up                              # wait for logs/up.done
make load-seed                       # 50 wallets, about 300,000 entries, then reconcile
uv run alembic downgrade 0007        # the "before" schema
make explain NAME=before
make load NAME=before                # wait for logs/load-before.done
uv run alembic upgrade head          # the "after" schema
make explain NAME=after
make load NAME=after                 # wait for logs/load-after.done
```

Do not run `make up` between the downgrade and the "before" run: it migrates to head again.
The "before" run adds transfers, so the "after" run reads a slightly larger ledger.

Outputs: `k6-<name>.json`, `k6-<name>.txt` and `explain-<name>.txt` in this directory. In the JSON,
p50 is `med`, and `p(95)` and `p(99)` are under `http_req_duration{route:...}`. RPS is the `count`
of `http_reqs{route:...}` divided by 60.

If the history p99 does not improve, record the numbers as they are and try the pool size
(`PAYFLOW_DB_POOL_SIZE`) as the second change.

## Results

One laptop with 16 CPU threads, which also ran k6. 50 virtual users, 60 s per run, one run each, no
failed request in any run. Times in ms. Commit `2158cc0`; the first lines of each `k6-*.txt` name
the schema revision.

| Run | Index | API processes | DB pool | History p50 | p95 | p99 | RPS | Transfer p50 | p95 | p99 | RPS |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `before` | old | 1 | 10 + 20 | 181 | 294 | 348 | 214 | 253 | 413 | 502 | 31 |
| `after` | new | 1 | 10 + 20 | 162 | 298 | 349 | 230 | 232 | 410 | 478 | 32 |
| `repeat` | new | 1 | 10 + 20 | 162 | 298 | 351 | 230 | 240 | 429 | 503 | 33 |
| `pool50` | new | 1 | 50 + 20 | 150 | 239 | 279 | 262 | 178 | 294 | 376 | 39 |
| `workers4-before` | old | 4 | 10 + 20 each | 69 | 128 | 196 | 550 | 151 | 360 | 862 | 78 |
| `workers4` | new | 4 | 10 + 20 each | 35 | 92 | 139 | 823 | 115 | 301 | 507 | 117 |

**The query alone** (`explain-before.txt`, `explain-after.txt`, first page of a wallet with about
6,000 entries): 12.3 ms and 3,085 buffers before, 0.41 ms and 242 buffers after. The old plan read
and sorted every entry of the wallet; the new one reads 51 entries in index order.

**What the runs say**

1. With one process, the history p99 did not change (348 and 349 ms). The time was not spent in
   this query.
2. A larger connection pool helped more than the index: p99 fell by about 20%.
3. The API process was the limit. Four processes gave 3.6 times the history requests per second.
   Only then did the index show: 550 to 823 requests per second, p99 196 to 139 ms.

**What was not changed.** `compose.yaml` still starts one process with a pool of 10 + 20. Four
processes with that pool can ask for 120 connections, more than PostgreSQL's default limit of 100,
and each process would report its own metrics. Both need a decision first.

`pool50` was run with `PAYFLOW_DB_POOL_SIZE=50`, the `workers4` runs with `WEB_CONCURRENCY=4`,
both set for the `api` service in a temporary compose override file. Later runs read a slightly
larger ledger. One run each is enough for the large differences here, not for small ones.
