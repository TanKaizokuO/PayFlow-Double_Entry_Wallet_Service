"""idempotency: idempotency_keys and transactions.idempotency_key_id

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE: tuple[str, ...] = (
    "CREATE TYPE idempotency_status AS ENUM ('in_progress', 'completed', 'failed')",
    # transaction_id has no foreign key: transactions.idempotency_key_id is the enforced link.
    """
    CREATE TABLE idempotency_keys (
        id uuid NOT NULL,
        user_id uuid NOT NULL,
        key text NOT NULL,
        method text NOT NULL,
        path text NOT NULL,
        request_hash char(64) NOT NULL,
        status idempotency_status NOT NULL,
        response_status integer NULL,
        response_body jsonb NULL,
        transaction_id uuid NULL,
        attempt integer NOT NULL DEFAULT 1,
        locked_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL,
        expires_at timestamptz NOT NULL,
        CONSTRAINT pk_idempotency_keys PRIMARY KEY (id),
        CONSTRAINT fk_idempotency_keys_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id),
        CONSTRAINT idem_key_unique_per_user UNIQUE (user_id, key),
        CONSTRAINT idem_key_length CHECK (char_length(key) BETWEEN 1 AND 255),
        CONSTRAINT idem_completed_has_response CHECK (
            status <> 'completed'
            OR (response_status IS NOT NULL AND response_body IS NOT NULL)
        )
    )
    """,
    "CREATE INDEX ix_idempotency_keys_status_locked_at ON idempotency_keys (status, locked_at)",
    "CREATE INDEX ix_idempotency_keys_expires_at ON idempotency_keys (expires_at)",
    # The backstop: whatever the application does, one key can post at most one transaction.
    """
    ALTER TABLE transactions
        ADD COLUMN idempotency_key_id uuid NULL,
        ADD CONSTRAINT uq_transactions_idempotency_key_id UNIQUE (idempotency_key_id),
        ADD CONSTRAINT fk_transactions_idempotency_key_id_idempotency_keys
            FOREIGN KEY (idempotency_key_id) REFERENCES idempotency_keys (id)
            ON DELETE SET NULL
    """,
)

DOWNGRADE: tuple[str, ...] = (
    "ALTER TABLE transactions DROP COLUMN idempotency_key_id",
    "DROP TABLE idempotency_keys",
    "DROP TYPE idempotency_status",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
