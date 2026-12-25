#!/usr/bin/env bash
# Fail when the models and the migrations disagree (spec 8.1). Nothing is written to the tree.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run alembic upgrade head
uv run alembic check
