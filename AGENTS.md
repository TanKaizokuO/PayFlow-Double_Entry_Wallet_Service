# PayFlow

A double-entry wallet ledger service (FastAPI, PostgreSQL 16, Redis 7) that proves its own
correctness. The spec is `PayFlow_Project_Spec.md`, the phase plan is `BUILD_PLAN.md`.

## Layers
`src/payflow/`: `routers` (HTTP only), `services` (rules and transactions), `repositories`
(SQL, returning dataclasses), `models`, `schemas`, `middleware`, `workers`, `ratelimit`, `core`.

- `routers` import no `models`, `repositories` or `sqlalchemy`.
- `services` import no `models`.
- `core` imports no other layer (`core/authz.py` reads repositories for ownership checks).
- Only `core/money.py` constructs amounts; role checks live only in `core/authz.py`.
- `make imports` checks the first three.

## Commands
| Purpose | Command |
|---|---|
| First setup | `make setup` |
| Postgres (54330) and Redis (63790) | `make deps-up`, `make deps-down` |
| Lint, format check, types, layers, unit tests | `make check` |
| Format | `make fmt` |
| Integration and crash tests | `make test-int` |
| Concurrency tests | `make test-concurrency` |
| Migrations, drift | `make migrate`, `make drift` |
| Workers | `make worker` |
| Full stack | `make up`, `make smoke`, `make down` |
| All CI steps | `make ci` |
| Demo | `make demo` |
| Load test | `make load-seed`, `make explain NAME=x`, `make load NAME=x` |
| Property tests, history checks | `make test-property`, `make verify` |

Long commands write `logs/<name>.log` and `logs/<name>.done`; check the done file once.

## Working rules
- One phase at a time (`BUILD_PLAN.md` section 4.1): tests with the code, run the acceptance
  commands, record the result in `docs/build-log.md`.
- Never add a git remote and never push.
- Never weaken, skip or delete a test or invariant to get green.
- Add dependencies with `uv add` and commit `uv.lock`.

## Code style
- Python 3.12, full type hints, ruff (line length 100), mypy strict on `core` and `services`.
- Money is `int` minor units (`BIGINT`), fields `amount_minor` and `currency`. No floats.
- UUID4 ids; `timestamptz` from `core/clock.utcnow()`.
- Errors only through `AppError(ErrorCode.X, detail)`; no `HTTPException`, no bare `except`.
- structlog only; never log tokens, passwords, raw emails or request bodies.
- Settings only in `core/config.py`; every variable is listed in `.env.example`.
- Migrations are the only schema source and each has a `downgrade()`.

## Docs
`docs/design.md` (how), `docs/decisions.md` (why), `docs/build-log.md` (what was run), `docs/failure-modes.md`.
