"""harness operations

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-24 00:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Remember which version is in use, and keep the results of batches."""
    op.add_column(
        "harnesses",
        sa.Column("current_version", sa.Integer(), server_default="1", nullable=False),
    )
    # Until now the newest version was always the one in use.
    op.execute(
        "UPDATE harnesses SET current_version = COALESCE((SELECT MAX(number) "
        "FROM harness_versions WHERE harness_versions.harness_id = harnesses.id), 1)"
    )
    op.create_table(
        "harness_batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "harness_id",
            sa.Uuid(),
            sa.ForeignKey("harnesses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="running"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_harness_batches_harness_id", "harness_batches", ["harness_id"])


def downgrade() -> None:
    """Drop the batches and the choice of version."""
    op.drop_table("harness_batches")
    op.drop_column("harnesses", "current_version")
