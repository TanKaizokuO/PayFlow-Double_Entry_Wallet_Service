"""Guided tour against the compose stack: `make demo`.

It moves money, shows an idempotent replay, reconciles, tampers with one audit row as the
database owner, shows that verification finds it, and restores the row. Needs the demo users
that the compose `migrate` service seeds. Exits with 1 as soon as a step is not as expected.
"""

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

BASE_URL = os.environ.get("PAYFLOW_DEMO_URL", "http://127.0.0.1:8080")
COMPOSE = shlex.split(os.environ.get("COMPOSE", "docker compose"))
ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "payflow-demo-password"  # public demo password, see payflow/cli.py


def step(title: str) -> None:
    print(f"\n== {title}")


def row(label: str, value: object) -> None:
    print(f"   {label:<28} {value}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"demo failed: {message}")


def psql(sql: str) -> str:
    """Run one statement as payflow_migrator, the only role that may rewrite the audit log."""
    command = [*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "payflow_migrator"]
    command += ["-d", "payflow", "-tA", "-v", "ON_ERROR_STOP=1", "-c", sql]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    expect(done.returncode == 0, f"psql: {done.stderr.strip()}")
    return done.stdout.strip()


def check(response: httpx.Response, status: int) -> Any:
    request = response.request
    expect(
        response.status_code == status,
        f"{request.method} {request.url.path}: {response.status_code} {response.text}",
    )
    return response.json()


def login(client: httpx.Client, email: str) -> dict[str, str]:
    body = {"email": email, "password": PASSWORD}
    response = client.post("/v1/auth/login", json=body)
    if response.status_code == 429:  # login allows 5 per minute and address
        wait = int(response.headers.get("Retry-After", "12"))
        row("login rate limited, waiting", f"{wait} s")
        time.sleep(wait)
        response = client.post("/v1/auth/login", json=body)
    token = check(response, 200)["access_token"]
    return {"Authorization": f"Bearer {token}"}


def wallet_of(email: str) -> str:
    # The API has no "list my wallets" route, so the demo asks the database.
    wallet = psql(
        "SELECT w.id FROM wallets w JOIN users u ON u.id = w.user_id"
        f" WHERE u.email = '{email}' AND w.currency = 'INR'"
    )
    expect(bool(wallet), f"no INR wallet for {email}: was the database seeded?")
    return wallet


def balance(client: httpx.Client, auth: dict[str, str], wallet: str) -> int:
    body = check(client.get(f"/v1/wallets/{wallet}", headers=auth), 200)
    return int(body["balance_minor"])


def money_movement(client: httpx.Client) -> None:
    step("Alice logs in, tops up and pays Bob (amounts in minor units, INR)")
    alice = login(client, "alice@payflow.dev")
    source, target = wallet_of("alice@payflow.dev"), wallet_of("bob@payflow.dev")
    row("balance at the start", balance(client, alice, source))

    topup = client.post(
        f"/v1/wallets/{source}/topup",
        json={"amount_minor": 5_000, "currency": "INR"},
        headers={**alice, "Idempotency-Key": str(uuid4())},
    )
    check(topup, 201)
    row("balance after top-up 5000", balance(client, alice, source))

    body = {
        "from_wallet_id": source,
        "to_wallet_id": target,
        "amount_minor": 2_500,
        "currency": "INR",
    }
    headers = {**alice, "Idempotency-Key": str(uuid4())}
    first = check(client.post("/v1/transactions/transfer", json=body, headers=headers), 201)
    after = balance(client, alice, source)
    row("transfer 2500", f"{first['status']}  {first['id']}")
    row("balance after transfer", after)

    retry = client.post("/v1/transactions/transfer", json=body, headers=headers)
    second = check(retry, 201)
    row("same request, same key", second["id"])
    row("Idempotent-Replay", retry.headers.get("Idempotent-Replay"))
    row("balance after retry", balance(client, alice, source))
    expect(retry.headers.get("Idempotent-Replay") == "true", "the retry was not a replay")
    expect(second["id"] == first["id"], "the retry made another transaction")
    expect(balance(client, alice, source) == after, "the retry moved money")

    step("Alice's ledger, newest first")
    page = check(client.get(f"/v1/wallets/{source}/transactions?limit=5", headers=alice), 200)
    for item in page["items"]:
        row(item["kind"], f"{item['signed_amount_minor']:>+10}  {item['created_at']}")


def verify(client: httpx.Client, admin: dict[str, str]) -> dict[str, Any]:
    report = check(client.get("/v1/admin/audit-logs/verify", headers=admin), 200)
    row("ok", report["ok"])
    row("rows checked", report["checked"])
    row("first_break", report["first_break"])
    return dict(report)


def tamper(client: httpx.Client, admin: dict[str, str]) -> None:
    step("Rewrite one audit row behind the service's back")
    seq = int(psql("SELECT max(seq) - 1 FROM audit_logs"))
    original = psql(f"SELECT after::text FROM audit_logs WHERE seq = {seq}")
    expect(bool(original), f"audit row {seq} has no `after` value to restore")
    try:
        psql(
            "UPDATE audit_logs SET after = jsonb_set(after, '{amount_minor}', '1')"
            f" WHERE seq = {seq}"
        )
        row("changed audit row, seq", seq)
        step("Verify the chain again")
        broken = verify(client, admin)
        expect(not broken["ok"], "the change was not detected")
        expect(broken["first_break"]["seq"] == seq, "the break is at the wrong row")
    finally:
        psql(f"UPDATE audit_logs SET after = $demo${original}$demo$::jsonb WHERE seq = {seq}")
    step("Restore the row and verify")
    expect(verify(client, admin)["ok"], "the chain is still broken after the restore")


def main() -> int:
    started = time.monotonic()
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        money_movement(client)

        step("The admin reconciles the ledger")
        admin = login(client, "admin@payflow.dev")
        report = check(client.post("/v1/admin/reconcile", headers=admin), 200)
        row("ok", report["ok"])
        row("total_drift_minor", report["total_drift_minor"])
        row("wallets checked", report["checked_wallets"])
        expect(report["ok"], f"reconciliation failed: {report['invariants']}")

        step("Verify the audit hash chain")
        expect(verify(client, admin)["ok"], "the chain was already broken")
        tamper(client, admin)

        step("Metrics")
        metrics = client.get("/metrics")
        for line in metrics.text.splitlines():
            if line.startswith(("ledger_drift_minor", "transfers_total")):
                print(f"   {line}")

    step(f"Done in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
