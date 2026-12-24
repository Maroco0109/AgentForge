"""harness hooks

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-23 00:01:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _parent(name: str, target: str, nullable: bool = False, gone: str = "CASCADE") -> sa.Column:
    key = sa.ForeignKey(f"{target}.id", ondelete=gone)
    return sa.Column(name, sa.Uuid(), key, nullable=nullable)


def upgrade() -> None:
    """Create the tables for scheduled and after-run hooks."""
    op.create_table(
        "harness_hooks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("harness_id", "harnesses"),
        _parent("version_id", "harness_versions"),
        sa.Column("key", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("input_dir", sa.Text(), nullable=True),
        sa.Column("next_run_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_harness_hooks_harness_id", "harness_hooks", ["harness_id"])
    op.create_table(
        "harness_hook_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("hook_id", "harness_hooks"),
        sa.Column("event_key", sa.String(80), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("input_dir", sa.Text(), nullable=False),
        _parent("chat_id", "harness_chats", nullable=True, gone="SET NULL"),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("hook_id", "event_key", name="uq_harness_hook_event"),
    )
    op.create_index("ix_harness_hook_runs_chat_id", "harness_hook_runs", ["chat_id"])


def downgrade() -> None:
    """Drop the hook tables."""
    op.drop_table("harness_hook_runs")
    op.drop_table("harness_hooks")
