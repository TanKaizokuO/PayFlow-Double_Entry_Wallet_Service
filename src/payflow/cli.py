"""Operator commands: `python -m payflow.cli <command>`.

`reconcile` and `verify-audit` exit with 1 when they find a problem, so scripts can rely on them.
"""

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import uuid4

from payflow.core.authz import Role
from payflow.core.clock import utcnow
from payflow.core.config import get_settings
from payflow.core.db import dispose_engine, transaction
from payflow.core.deps import Actor
from payflow.core.logging import configure_logging
from payflow.core.money import Money
from payflow.core.security import hash_password
from payflow.repositories import users as user_repo
from payflow.repositories import wallets as wallet_repo
from payflow.services import audit, idempotency, ledger, reconciliation, wallets

# Public on purpose: demo accounts for local use. `seed` refuses to create them in production.
DEMO_PASSWORD = "payflow-demo-password"
DEMO_CURRENCY = "INR"


@dataclass(frozen=True, slots=True)
class DemoUser:
    email: str
    role: Role
    funded_minor: int = 0


DEMO_USERS = (
    DemoUser("admin@payflow.dev", Role.ADMIN),
    DemoUser("support@payflow.dev", Role.SUPPORT),
    DemoUser("alice@payflow.dev", Role.CUSTOMER, funded_minor=100_000),
    DemoUser("bob@payflow.dev", Role.CUSTOMER, funded_minor=50_000),
)


async def reconcile(args: argparse.Namespace) -> int:
    # Logs follow sys.stdout. Keep them out of the report, which scripts may parse.
    with contextlib.redirect_stdout(sys.stderr):
        report = await reconciliation.run()
    if args.json:
        print(json.dumps(report.as_dict(), default=str, indent=2))
        return 0 if report.ok else 1
    print(f"wallets checked: {report.checked_wallets}")
    print(f"total drift:     {report.total_drift_minor}")
    for name, result in report.invariants.items():
        print(f"{name}: {'ok' if result.ok else 'BROKEN'}")
        for violation in result.violations:
            print(f"    {json.dumps(violation, default=str)}")
    print("result: ok" if report.ok else "result: FAILED")
    return 0 if report.ok else 1


async def seed_system(args: argparse.Namespace) -> int:
    currencies = get_settings().currencies
    async with transaction() as conn:
        await wallet_repo.ensure_system_wallets(conn, currencies, utcnow())
    print(f"system wallets ready: {', '.join(currencies)}")
    return 0


async def seed(args: argparse.Namespace) -> int:
    """Create the demo data. Safe to repeat."""
    await seed_system(args)
    if get_settings().env == "production":
        print("production: demo users are not created")
        return 0
    for demo in DEMO_USERS:
        await _seed_user(demo)
        print(f"demo user ready: {demo.email} ({demo.role.value})")
    return 0


async def _seed_user(demo: DemoUser) -> None:
    async with transaction() as conn:
        user = await user_repo.get_by_email(conn, demo.email)
        if user is None:
            user = await user_repo.create(
                conn,
                user_id=uuid4(),
                email=demo.email,
                password_hash=hash_password(DEMO_PASSWORD),
                role=demo.role.value,
                created_at=utcnow(),
            )
    if user is None:
        raise RuntimeError(f"{demo.email} was created by another process, run the seed again")
    if not demo.funded_minor:
        return

    actor = Actor(user_id=user.id, role=demo.role)
    async with transaction(read_only=True) as conn:
        wallet = await wallet_repo.get_by_user_currency(conn, user.id, DEMO_CURRENCY)
    if wallet is None:
        await wallets.create(actor, DEMO_CURRENCY, None)
        async with transaction(read_only=True) as conn:
            wallet = await wallet_repo.get_by_user_currency(conn, user.id, DEMO_CURRENCY)
    if wallet is None:
        raise RuntimeError(f"the wallet of {demo.email} is missing")
    # Version 0 means that no money ever moved, also if an earlier seed died half way.
    if wallet.version == 0:
        await ledger.topup(actor, wallet.id, Money(demo.funded_minor, DEMO_CURRENCY), None)


async def sweep(args: argparse.Namespace) -> int:
    now = utcnow()
    print(f"stale keys resolved: {await idempotency.sweep_stale(now)}")
    print(f"expired keys purged: {await idempotency.purge_expired(now)}")
    return 0


async def verify_audit(args: argparse.Namespace) -> int:
    report = await audit.verify()
    print(f"audit rows checked: {report.checked}")
    if report.first_break is not None:
        print(f"first break: seq {report.first_break.seq} ({report.first_break.reason})")
    print("result: ok" if report.ok else "result: FAILED")
    return 0 if report.ok else 1


Command = Callable[[argparse.Namespace], Awaitable[int]]

COMMANDS: dict[str, tuple[Command, str]] = {
    "reconcile": (reconcile, "check the ledger invariants, exit 1 if one is broken"),
    "seed-system": (seed_system, "create the system funding wallets"),
    "seed": (seed, "create the system wallets and the demo users"),
    "sweep": (sweep, "resolve stale idempotency keys and purge expired ones"),
    "verify-audit": (verify_audit, "walk the audit hash chain, exit 1 if it is broken"),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m payflow.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        command = commands.add_parser(name, help=help_text)
        if name == "reconcile":
            command.add_argument("--json", action="store_true", help="print the full report")
    return parser


async def _run(args: argparse.Namespace) -> int:
    command, _ = COMMANDS[args.command]
    try:
        return await command(args)
    finally:
        await dispose_engine()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
