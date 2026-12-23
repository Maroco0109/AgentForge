"""harness builder

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23 00:00:00.000000+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _created(name: str = "created_at") -> sa.Column:
    return sa.Column(name, sa.DateTime(), server_default=sa.func.now(), nullable=False)


def _parent(name: str, target: str, nullable: bool = False) -> sa.Column:
    key = sa.ForeignKey(f"{target}.id", ondelete="CASCADE")
    return sa.Column(name, sa.Uuid(), key, nullable=nullable)


def upgrade() -> None:
    """Create the harness builder tables."""
    op.create_table(
        "harnesses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("user_id", "users"),
        sa.Column("slug", sa.String(80), nullable=False, unique=True),
        sa.Column("title", sa.String(80), nullable=False),
        _created(),
    )
    op.create_index("ix_harnesses_user_id", "harnesses", ["user_id"])
    op.create_table(
        "harness_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("harness_id", "harnesses"),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
        _created("approved_at"),
        sa.UniqueConstraint("harness_id", "number", name="uq_harness_version_number"),
    )
    op.create_table(
        "harness_chats",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("user_id", "users"),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        _parent("version_id", "harness_versions", nullable=True),
        sa.Column("input_dir", sa.Text(), nullable=True),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("state", sa.JSON(), nullable=False),
        _created(),
        _created("updated_at"),
    )
    op.create_index("ix_harness_chats_user_id", "harness_chats", ["user_id"])
    op.create_table(
        "harness_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("chat_id", "harness_chats"),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="running"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("model", sa.String(80), nullable=True),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=False),
        _created("started_at"),
    )
    op.create_index("ix_harness_runs_chat_id", "harness_runs", ["chat_id"])
    op.create_table(
        "harness_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _parent("chat_id", "harness_chats"),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        _created(),
    )
    op.create_index("ix_harness_events_chat_id", "harness_events", ["chat_id"])
    op.create_table(
        "harness_approvals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _parent("chat_id", "harness_chats"),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("tool", sa.String(80), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        _created(),
    )
    op.create_index("ix_harness_approvals_chat_id", "harness_approvals", ["chat_id"])


def downgrade() -> None:
    """Drop the harness builder tables."""
    for table in ("approvals", "events", "runs", "chats", "versions"):
        op.drop_table(f"harness_{table}")
    op.drop_table("harnesses")
