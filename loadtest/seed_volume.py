"""Bulk data for the load test: 50 wallets and about 300,000 ledger entries.

Balanced pairs are written with COPY as the migrator role, and the wallet balances move in the
same transaction. The ledger trigger still checks every transaction. Reconciliation runs at the
end. The data depends only on SEED. Run it once against a development database:

    uv run python loadtest/seed_volume.py
"""

import asyncio
import random
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from uuid import UUID

import psycopg

from payflow.cli import DEMO_PASSWORD
from payflow.core.config import get_settings
from payflow.core.db import dispose_engine
from payflow.core.security import hash_password
from payflow.services import reconciliation

SEED = 20260101
USERS = 50
TRANSFERS = 150_000
MAX_AMOUNT = 500
# More than one wallet can send even if every transfer were its own, so none goes negative.
FUNDING = 1_000_000_000
CURRENCY = "INR"
BATCH = 5_000
# Fixed and in the past, so rows written by the load test always sort as newer.
START = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Movement:
    id: UUID
    sender: int
    receiver: int
    amount_minor: int


# The k6 script builds the same ids, so it needs no file from this script.
def wallet_id(n: int) -> UUID:
    return UUID(f"10ad0000-0000-4000-8000-{n:012d}")


def user_id(n: int) -> UUID:
    return UUID(f"10ad0001-0000-4000-8000-{n:012d}")


def email(n: int) -> str:
    return f"load{n}@payflow.dev"


def plan_transfers(seed: int, users: int, count: int) -> Iterator[Movement]:
    """Deterministic transfers between users numbered from 1."""
    rng = random.Random(seed)
    for _ in range(count):
        sender, receiver = rng.sample(range(1, users + 1), 2)
        yield Movement(
            id=UUID(int=rng.getrandbits(128), version=4),
            sender=sender,
            receiver=receiver,
            amount_minor=rng.randint(1, MAX_AMOUNT),
        )


def _copy_movements(
    cur: psycopg.Cursor, kind: str, system: UUID, movements: list[Movement], offset: int
) -> None:
    """Write transactions and their entries. User number 0 is the system wallet."""

    def wallet(n: int) -> UUID:
        return system if n == 0 else wallet_id(n)

    stamped = [(m, START + timedelta(seconds=offset + i)) for i, m in enumerate(movements)]
    with cur.copy(
        "COPY transactions (id, kind, status, amount_minor, currency, initiated_by,"
        " from_wallet_id, to_wallet_id, created_at, updated_at) FROM STDIN"
    ) as copy:
        for m, at in stamped:
            initiator = user_id(m.sender or m.receiver)
            copy.write_row(
                (m.id, kind, "posted", m.amount_minor, CURRENCY, initiator,
                 wallet(m.sender), wallet(m.receiver), at, at)
            )  # fmt: skip
    with cur.copy(
        "COPY ledger_entries (transaction_id, wallet_id, currency, amount_minor, created_at)"
        " FROM STDIN"
    ) as copy:
        for m, at in stamped:
            copy.write_row((m.id, wallet(m.sender), CURRENCY, -m.amount_minor, at))
            copy.write_row((m.id, wallet(m.receiver), CURRENCY, m.amount_minor, at))

    deltas: Counter[UUID] = Counter()
    versions: Counter[UUID] = Counter()
    for m in movements:
        deltas[wallet(m.sender)] -= m.amount_minor
        deltas[wallet(m.receiver)] += m.amount_minor
        versions[wallet(m.sender)] += 1
        versions[wallet(m.receiver)] += 1
    cur.executemany(
        "UPDATE wallets SET balance_minor = balance_minor + %s, version = version + %s"
        " WHERE id = %s",
        [(deltas[key], versions[key], key) for key in sorted(versions)],
    )


def seed(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE id = %s", (user_id(1),))
        if cur.fetchone() is not None:
            print("load users exist already: nothing to write")
            return
        cur.execute("SELECT id FROM wallets WHERE kind = 'system' AND currency = %s", (CURRENCY,))
        row = cur.fetchone()
        if row is None:
            raise SystemExit("no system wallet: run `make up` first")
        system: UUID = row[0]
        # The trigger looks entries up by transaction. On a table without statistics the planner
        # could pick a sequential scan there, which makes the load quadratic.
        cur.execute("SET enable_seqscan = off")

        password_hash = hash_password(DEMO_PASSWORD)
        with conn.transaction():
            for n in range(1, USERS + 1):
                cur.execute(
                    "INSERT INTO users (id, email, password_hash, role, created_at)"
                    " VALUES (%s, %s, %s, 'customer', %s)",
                    (user_id(n), email(n), password_hash, START),
                )
                cur.execute(
                    "INSERT INTO wallets (id, user_id, kind, currency, created_at)"
                    " VALUES (%s, %s, 'user', %s, %s)",
                    (wallet_id(n), user_id(n), CURRENCY, START),
                )
            funding = [Movement(UUID(int=n, version=4), 0, n, FUNDING) for n in range(1, USERS + 1)]
            _copy_movements(cur, "topup", system, funding, 0)

        offset = USERS
        for batch in batched(plan_transfers(SEED, USERS, TRANSFERS), BATCH):
            with conn.transaction():
                _copy_movements(cur, "transfer", system, list(batch), offset)
            offset += len(batch)
            print(f"transfers written: {offset - USERS}", flush=True)
        cur.execute("ANALYZE wallets, transactions, ledger_entries")


async def _reconcile() -> bool:
    try:
        return (await reconciliation.run()).ok
    finally:
        await dispose_engine()


def main() -> int:
    settings = get_settings()
    if settings.env == "production":
        raise SystemExit("refusing to write load data in production")
    url = settings.migrator_database_url.replace("+psycopg", "")
    with psycopg.connect(url, autocommit=True) as conn:
        seed(conn)
    ok = asyncio.run(_reconcile())
    print(f"reconcile: {'ok' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
