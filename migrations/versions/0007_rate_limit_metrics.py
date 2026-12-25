"""Rate limit aggregates.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_metrics",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("allowed", sa.BigInteger(), nullable=False),
        sa.Column("rejected", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint(
            "window_start", "route", "role", name="uq_rate_limit_metrics_window_route_role"
        ),
    )


def downgrade() -> None:
    op.drop_table("rate_limit_metrics")
