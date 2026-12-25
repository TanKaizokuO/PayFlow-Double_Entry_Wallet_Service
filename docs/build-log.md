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
- Not run: load test, `docker compose --profile obs`, the CI workflow, coverage.
