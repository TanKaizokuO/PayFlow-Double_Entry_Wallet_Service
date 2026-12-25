SHELL := /bin/bash
.DEFAULT_GOAL := check

UV ?= uv
RUN := $(UV) run
COMPOSE ?= docker compose
SEEDS ?= 1 2 3 4 5
HYPOTHESIS_PROFILE ?= ci
TEST_DATABASE_URL ?= postgresql+asyncpg://payflow_app:payflow_app@127.0.0.1:54330/payflow_test
comma := ,
empty :=
space := $(empty) $(empty)

.PHONY: worker setup deps-up deps-down fmt fmt-check lint typecheck imports test check test-int \
	test-concurrency test-property verify verify-bg drift migrate up down smoke demo ci ci-steps coverage \
	load load-seed load-run explain

setup:
	$(UV) sync
	test -f .env || cp .env.example .env
	mkdir -p logs
	rm -f logs/pull.done
	(for image in postgres:16-alpine redis:7-alpine grafana/k6 python:3.12-slim; do \
		docker pull $$image || exit 1; done > logs/pull.log 2>&1; echo $$? > logs/pull.done) &

deps-up:
	$(COMPOSE) up -d --wait postgres redis

deps-down:
	$(COMPOSE) stop postgres redis

fmt:
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

fmt-check:
	$(RUN) ruff format --check .

lint:
	$(RUN) ruff check .

typecheck:
	$(RUN) mypy

imports:
	$(RUN) lint-imports

test:
	$(RUN) pytest tests/unit

check: lint fmt-check typecheck imports test

test-int: deps-up
	$(RUN) pytest tests/integration tests/crash

test-concurrency: deps-up
	$(RUN) pytest tests/concurrency

# Set HYPOTHESIS_SEED to repeat a run. Otherwise a new seed is chosen and printed.
test-property: deps-up
	@seed=$${HYPOTHESIS_SEED:-$$RANDOM}; \
	echo "Hypothesis seed $$seed"; \
	HYPOTHESIS_PROFILE=$(HYPOTHESIS_PROFILE) $(RUN) pytest tests/property \
		--hypothesis-seed=$$seed --durations=5 || { \
	echo "REPRO: make test-property HYPOTHESIS_PROFILE=$(HYPOTHESIS_PROFILE) HYPOTHESIS_SEED=$$seed"; \
	exit 1; }

# Runs in the foreground, so that CI sees the result. `make verify-bg` does not wait.
verify: deps-up
	@mkdir -p logs
	@rm -f logs/verify.done logs/history-*.verdict.json
	@VERIFY_SEEDS=$(subst $(space),$(comma),$(strip $(SEEDS))) $(RUN) pytest tests/history 2>&1 \
		| tee logs/verify.log; code=$${PIPESTATUS[0]}; \
	$(RUN) python -m tests.history.report $(SEEDS) || code=1; \
	echo $$code > logs/verify.done; exit $$code

verify-bg:
	mkdir -p logs
	rm -f logs/verify.done
	(nohup $(MAKE) verify SEEDS="$(SEEDS)" > logs/verify-bg.log 2>&1 \
		|| test -f logs/verify.done || echo 1 > logs/verify.done) &
	@echo "Running in the background: check logs/verify.done, then logs/verify.log"

migrate: deps-up
	$(RUN) alembic upgrade head

drift: deps-up
	./scripts/drift_check.sh

coverage: deps-up
	mkdir -p docs/proof
	set -o pipefail; $(RUN) pytest tests/unit tests/integration \
		--cov=payflow.services --cov-report=term | tee docs/proof/coverage.txt

up:
	mkdir -p logs
	rm -f logs/up.done
	(nohup $(COMPOSE) up -d --build --wait > logs/up.log 2>&1; echo $$? > logs/up.done) &
	@echo "Building in the background: check logs/up.done, then logs/up.log"

down:
	$(COMPOSE) down

smoke:
	./scripts/smoke.sh

worker: deps-up
	$(RUN) python -m payflow.workers

demo:
	mkdir -p docs/proof
	$(COMPOSE) up -d --build --wait
	set -o pipefail; $(RUN) python scripts/demo.py | tee docs/proof/demo-transcript.txt

# Load test (docs/proof/optimization.md). Needs `make up`, then `make load-seed` once.
load-seed: deps-up
	$(RUN) python loadtest/seed_volume.py

explain:
	@test -n "$(NAME)" || { echo "usage: make explain NAME=before"; exit 1; }
	mkdir -p docs/proof
	set -o pipefail; $(COMPOSE) exec -T postgres psql -U payflow_migrator -d payflow \
		-v ON_ERROR_STOP=1 < loadtest/explain_listing.sql | tee docs/proof/explain-$(NAME).txt

load:
	@test -n "$(NAME)" || { echo "usage: make load NAME=before"; exit 1; }
	mkdir -p logs docs/proof
	rm -f logs/load-$(NAME).done
	(nohup $(MAKE) load-run NAME=$(NAME) > logs/load-$(NAME).log 2>&1; \
		echo $$? > logs/load-$(NAME).done) &
	@echo "Running in the background: check logs/load-$(NAME).done, then logs/load-$(NAME).log"

# --no-deps everywhere: the migrate service would upgrade a downgraded "before" database.
load-run:
	PAYFLOW_LOGIN_IP_LIMIT_PER_MIN=1000 $(COMPOSE) up -d --wait --no-deps api
	{ echo "commit: $$(git rev-parse HEAD)"; \
		echo "uncommitted files: $$(git status --porcelain | wc -l)"; \
		echo "schema revision: $$($(COMPOSE) exec -T postgres psql -U payflow_migrator \
			-d payflow -tAc 'SELECT version_num FROM alembic_version')"; \
	} > docs/proof/k6-$(NAME).txt
	status=0; $(COMPOSE) --profile load run --rm --no-deps --user "$$(id -u):$$(id -g)" k6 \
		run --summary-export=/proof/k6-$(NAME).json /loadtest/k6/wallet_history.js \
		>> docs/proof/k6-$(NAME).txt 2>&1 || status=$$?; \
	$(RUN) python loadtest/strip_tokens.py docs/proof/k6-$(NAME).json || status=$$?; \
	$(COMPOSE) up -d --wait --no-deps api; exit $$status

# The CI workflow's steps, in order, stopping at the first failure.
ci-steps: lint fmt-check typecheck imports drift test test-int test-concurrency
	PAYFLOW_DATABASE_URL=$(TEST_DATABASE_URL) $(RUN) python -m payflow.cli reconcile
	$(MAKE) verify SEEDS="1 2 3"
	docker build -t payflow:ci .

ci:
	mkdir -p logs
	rm -f logs/ci.done
	(nohup $(MAKE) ci-steps > logs/ci.log 2>&1; echo $$? > logs/ci.done) &
	@echo "Running in the background: check logs/ci.done, then logs/ci.log"
