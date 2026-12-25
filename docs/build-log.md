# Build log

## P00 to P03, P19, P24 — PARTIAL (written, never run)
- Date: 2026-12-25. Not committed.
- Built: project files, core modules, auth, health and metrics endpoints, app factory,
  migrations 0001 and 0002, test harness, compose, Dockerfile, smoke script, CI workflow.
- Acceptance: nothing has been run. No tests, lint, type check, build or migration.
- Follow-ups: run `uv lock` (the Dockerfile and CI use `--frozen`), then `make check`,
  `make test-int`, `make drift`, `make up`, `make smoke`, `make ci`. Coverage number and image
  size are not measured yet.

## P22, P23, P25 — PARTIAL (written, never run)
- Date: 2026-12-25. Not committed.
- Built: volume seed, k6 script, migration 0008, compose profiles `load` and `obs`, demo script,
  dashboard, README, design doc.
- Acceptance: nothing has been run. No load numbers, query plans or demo transcript exist.
- Follow-ups: the steps in `docs/proof/optimization.md`, then `make demo` and
  `docker compose --profile obs up -d`. Then put real results into README.md.

## First run of everything except the load test
- Date: 2026-12-25, one laptop.
- Passed: ruff, mypy (77 files), import rules, 159 unit tests, schema drift, 176 integration and
  crash tests, concurrency tests three times (6 each), 9 property tests (seed 4826), `make verify`
  with seeds 1 to 5, image build, `make up`, `make smoke`, `make demo`.
- Fixed on the way: lint and type errors, and one test that expected JSONB as text
  (`test_reconcile.py`). No fault was found in the ledger code.
- Not run in this step: load test, `docker compose --profile obs`, the CI workflow, coverage.

## Load test, limiter benchmark, coverage and monitoring
- Date: 2026-12-25, one laptop.
- Load test: six runs of 60 s, 0 failed requests, reconcile ok afterwards. The index alone did not
  improve p99; the single API process was the limit. Numbers in `docs/proof/optimization.md`.
- Limiter benchmark: `docs/proof/ratelimit-bench.md`, with a 10 s window instead of the default 60 s.
- Coverage of `payflow.services`: 91% (327 unit and integration tests), `docs/proof/coverage.txt`.
- Monitoring profile: Prometheus scrapes `api` and `worker`; 5 of the 6 Grafana panels had data after
  the demo, and the sixth, "Rate limit rejections", after a stream of failed logins.
- Not run: the CI workflow on GitHub. Its steps passed one by one on the laptop, except the
  `payflow:ci` image build (the same Dockerfile was built as `payflow:dev`).
- Fixed on the way: k6 wrote the demo users' login tokens into its summary files. The secret scan
  stopped the commit; `loadtest/strip_tokens.py` now removes them after each run.
