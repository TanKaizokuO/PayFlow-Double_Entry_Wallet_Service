"""keyset index for the wallet history, replacing the plain wallet_id index (D-13)

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW = "ix_ledger_entries_wallet_created_id"
OLD = "ix_ledger_entries_wallet_id"


def upgrade() -> None:
    # CONCURRENTLY does not block writes and cannot run inside a transaction.
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an invalid index behind, so start clean.
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {NEW}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY {NEW}"
            " ON ledger_entries (wallet_id, created_at DESC, id DESC)"
        )
        # wallet_id leads the new index, so it serves every lookup the old one did.
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {OLD}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {OLD}")
        op.execute(f"CREATE INDEX CONCURRENTLY {OLD} ON ledger_entries (wallet_id)")
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {NEW}")
