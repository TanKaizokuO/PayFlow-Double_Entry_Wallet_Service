# Wallet history index: before and after

**Not measured yet.** The load test has not been run. Nothing below is a result.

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

| Route | Run | p50 | p95 | p99 | RPS | Commit |
|---|---|---|---|---|---|---|
| history | before | - | - | - | - | - |
| history | after | - | - | - | - | - |
| transfer | before | - | - | - | - | - |
| transfer | after | - | - | - | - | - |

Query plans and buffer counts: not captured yet.
