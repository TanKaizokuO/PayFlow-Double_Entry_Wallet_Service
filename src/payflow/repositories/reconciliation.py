"""The ledger invariants I1 to I6 as set-based SQL. Each check returns only violations."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# I1: money is conserved. All entries of a currency sum to zero.
I1_CONSERVATION = """
SELECT currency, CAST(SUM(amount_minor) AS bigint) AS sum_minor
FROM ledger_entries
GROUP BY currency
HAVING SUM(amount_minor) <> 0
ORDER BY currency
"""

# I2: no user wallet is negative.
I2_NON_NEGATIVE = """
SELECT CAST(id AS text) AS wallet_id, currency, balance_minor
FROM wallets
WHERE kind = 'user' AND balance_minor < 0
ORDER BY id
"""

# I3: the cached balance equals the sum of the entries.
I3_PROJECTION = """
SELECT w.id AS wallet_id,
       w.currency AS currency,
       w.balance_minor AS cached_minor,
       CAST(COALESCE(e.total, 0) AS bigint) AS ledger_minor,
       CAST(w.balance_minor - COALESCE(e.total, 0) AS bigint) AS drift_minor
FROM wallets w
LEFT JOIN (
    SELECT wallet_id, SUM(amount_minor) AS total FROM ledger_entries GROUP BY wallet_id
) e ON e.wallet_id = w.id
WHERE w.balance_minor <> COALESCE(e.total, 0)
ORDER BY w.id
"""

# I4: posted and reversed transactions balance over two or more entries. Others have none.
I4_BALANCED = """
SELECT CAST(t.id AS text) AS transaction_id,
       CAST(t.status AS text) AS status,
       COALESCE(e.entry_count, 0) AS entry_count,
       CAST(COALESCE(e.total, 0) AS bigint) AS sum_minor
FROM transactions t
LEFT JOIN (
    SELECT transaction_id, COUNT(*) AS entry_count, SUM(amount_minor) AS total
    FROM ledger_entries GROUP BY transaction_id
) e ON e.transaction_id = t.id
WHERE (t.status IN ('posted', 'reversed')
       AND (COALESCE(e.entry_count, 0) < 2 OR e.total <> 0))
   OR (t.status IN ('pending', 'failed') AND COALESCE(e.entry_count, 0) > 0)
ORDER BY t.id
"""

# I5: one key gives at most one transaction, and a key that completed with a 2xx and a
# transaction points at a posted (or later reversed) transaction that points back.
I5_IDEMPOTENCY = """
SELECT CAST(k.id AS text) AS idempotency_key_id,
       CAST(k.transaction_id AS text) AS transaction_id,
       'completed key without its posted transaction' AS reason
FROM idempotency_keys k
LEFT JOIN transactions t ON t.id = k.transaction_id
WHERE k.status = 'completed'
  AND k.response_status BETWEEN 200 AND 299
  AND k.transaction_id IS NOT NULL
  AND (t.id IS NULL
       OR t.status NOT IN ('posted', 'reversed')
       OR t.idempotency_key_id IS DISTINCT FROM k.id)
UNION ALL
SELECT CAST(idempotency_key_id AS text), NULL, 'more than one transaction for the key'
FROM transactions
WHERE idempotency_key_id IS NOT NULL
GROUP BY idempotency_key_id
HAVING COUNT(*) > 1
ORDER BY 1
"""

# I6: a reversal negates its original wallet by wallet, and both rows link to each other.
I6_REVERSALS = """
SELECT CAST(r.id AS text) AS transaction_id,
       'reversal and original are not linked' AS reason
FROM transactions r
LEFT JOIN transactions o ON o.id = r.reverses_transaction_id
WHERE r.kind = 'reversal'
  AND (o.id IS NULL OR o.status <> 'reversed' OR o.reversed_by IS DISTINCT FROM r.id)
UNION ALL
SELECT CAST(o.id AS text), 'reversed transaction without its reversal'
FROM transactions o
LEFT JOIN transactions r ON r.id = o.reversed_by
WHERE o.status = 'reversed'
  AND (r.id IS NULL OR r.kind <> 'reversal'
       OR r.reverses_transaction_id IS DISTINCT FROM o.id)
UNION ALL
SELECT CAST(p.reversal_id AS text), 'entries do not negate the original'
FROM (
    SELECT r.id AS reversal_id, e.wallet_id, SUM(e.amount_minor) AS total
    FROM transactions r
    JOIN ledger_entries e ON e.transaction_id IN (r.id, r.reverses_transaction_id)
    WHERE r.kind = 'reversal'
    GROUP BY r.id, e.wallet_id
) p
WHERE p.total <> 0
ORDER BY 1, 2
"""


@dataclass(frozen=True, slots=True)
class WalletDrift:
    wallet_id: UUID
    currency: str
    cached_minor: int
    ledger_minor: int
    drift_minor: int


@dataclass(frozen=True, slots=True)
class InvariantResult:
    ok: bool
    violations: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LedgerCheck:
    checked_wallets: int
    drifts: list[WalletDrift]
    invariants: Mapping[str, InvariantResult]

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.invariants.values())


async def _violations(conn: AsyncConnection, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in (await conn.execute(text(sql))).mappings()]


async def count_wallets(conn: AsyncConnection) -> int:
    return int((await conn.execute(text("SELECT COUNT(*) FROM wallets"))).scalar_one())


async def find_drifts(conn: AsyncConnection) -> list[WalletDrift]:
    return [WalletDrift(**row) for row in await _violations(conn, I3_PROJECTION)]


async def check_all(conn: AsyncConnection) -> LedgerCheck:
    """Run every invariant. Use one snapshot, or concurrent transfers look like drift."""
    drifts = await find_drifts(conn)
    found: dict[str, list[dict[str, Any]]] = {
        "I1": await _violations(conn, I1_CONSERVATION),
        "I2": await _violations(conn, I2_NON_NEGATIVE),
        "I3": [
            {
                "wallet_id": str(drift.wallet_id),
                "currency": drift.currency,
                "drift_minor": drift.drift_minor,
            }
            for drift in drifts
        ],
        "I4": await _violations(conn, I4_BALANCED),
        "I5": await _violations(conn, I5_IDEMPOTENCY),
        "I6": await _violations(conn, I6_REVERSALS),
    }
    return LedgerCheck(
        checked_wallets=await count_wallets(conn),
        drifts=drifts,
        invariants={
            name: InvariantResult(ok=not rows, violations=rows) for name, rows in found.items()
        },
    )
