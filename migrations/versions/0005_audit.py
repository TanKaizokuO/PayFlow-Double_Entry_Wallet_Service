"""audit: the append-only, hash-chained audit_logs table

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE: tuple[str, ...] = (
    # seq is not an identity: the application assigns it under a lock, so that it has no gaps.
    """
    CREATE TABLE audit_logs (
        seq bigint NOT NULL,
        id uuid NOT NULL,
        actor_id uuid NULL,
        action text NOT NULL,
        entity_type text NOT NULL,
        entity_id text NOT NULL,
        before jsonb NULL,
        after jsonb NULL,
        request_id text NULL,
        created_at timestamptz NOT NULL,
        prev_hash char(64) NOT NULL,
        hash char(64) NOT NULL,
        CONSTRAINT pk_audit_logs PRIMARY KEY (seq),
        CONSTRAINT uq_audit_logs_id UNIQUE (id)
    )
    """,
    "CREATE INDEX ix_audit_logs_created_at_seq ON audit_logs (created_at, seq)",
    "REVOKE UPDATE, DELETE, TRUNCATE ON audit_logs FROM payflow_app",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE audit_logs")
