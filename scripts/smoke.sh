#!/usr/bin/env bash
# End-to-end check of a running stack (make up). Needs curl and python3.
# Logs in three times, so run it at most once a minute (login is limited to 5/min per IP).
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
ADMIN_EMAIL="admin@payflow.dev"
# The public demo password of `python -m payflow.cli seed`.
DEMO_PASSWORD="payflow-demo-password"
USER_PASSWORD="smoke-test-password"
RUN_ID="$(date +%s)-$$"

# json KEY: print one top-level field of the JSON on stdin.
json() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

# call METHOD PATH [BODY] [TOKEN] [IDEMPOTENCY_KEY]
call() {
    local args=(--silent --show-error --fail-with-body -X "$1" "$BASE_URL$2")
    if [[ -n "${3:-}" ]]; then args+=(-H 'Content-Type: application/json' -d "$3"); fi
    if [[ -n "${4:-}" ]]; then args+=(-H "Authorization: Bearer $4"); fi
    if [[ -n "${5:-}" ]]; then args+=(-H "Idempotency-Key: $5"); fi
    curl "${args[@]}"
}

login() { call POST /v1/auth/login "{\"email\":\"$1\",\"password\":\"$2\"}" | json access_token; }

new_user() {
    local email="smoke-$1-$RUN_ID@example.com"
    call POST /v1/auth/register "{\"email\":\"$email\",\"password\":\"$USER_PASSWORD\"}" >/dev/null
    login "$email" "$USER_PASSWORD"
}

echo "ready";      call GET /ready >/dev/null
echo "users";      alice="$(new_user a)"; bob="$(new_user b)"
echo "wallets"
from="$(call POST /v1/wallets '{"currency":"INR"}' "$alice" "wa-$RUN_ID" | json id)"
to="$(call POST /v1/wallets '{"currency":"INR"}' "$bob" "wb-$RUN_ID" | json id)"
echo "topup"
call POST "/v1/wallets/$from/topup" '{"amount_minor":5000,"currency":"INR"}' \
    "$alice" "topup-$RUN_ID" >/dev/null
echo "transfer"
call POST /v1/transactions/transfer \
    "{\"from_wallet_id\":\"$from\",\"to_wallet_id\":\"$to\",\"amount_minor\":1200,\"currency\":\"INR\"}" \
    "$alice" "transfer-$RUN_ID" >/dev/null
echo "history";    call GET "/v1/wallets/$from/transactions" '' "$alice" | json items >/dev/null
balance="$(call GET "/v1/wallets/$from" '' "$alice" | json balance_minor)"
[[ "$balance" == "3800" ]] || { echo "expected balance 3800, got $balance" >&2; exit 1; }
echo "reconcile"
admin="$(login "$ADMIN_EMAIL" "$DEMO_PASSWORD")"
ok="$(call POST /v1/admin/reconcile '' "$admin" | json ok)"
[[ "$ok" == "True" ]] || { echo "reconciliation failed" >&2; exit 1; }
echo "smoke ok"
