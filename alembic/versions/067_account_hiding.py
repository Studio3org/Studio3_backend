"""Deactivate and delete with 30 days to come back.

Revision ID: 067_account_hiding
Revises: 066_chat_messages_by_time

An account can now be hidden (deactivated, or waiting 30 days to be deleted) instead of being
erased on the spot. account_state says which; hidden_at is what every public query checks.
Accounts deleted the old way are marked "deleted".
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "067_account_hiding"
down_revision: Union[str, None] = "066_chat_messages_by_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("account_state", sa.String(24), nullable=False, server_default="active"))
    op.add_column("users", sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("deletion_scheduled_for", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("leave_reason", sa.String(32), nullable=True))
    op.add_column("users", sa.Column("seller_return", postgresql.JSONB(), nullable=True))
    op.execute("UPDATE users SET account_state = 'deleted' WHERE deleted_at IS NOT NULL")
    # Few rows are ever hidden; the day-30 job reads them by date.
    op.create_index(
        "ix_users_hidden", "users", ["id"], unique=False,
        postgresql_where=sa.text("hidden_at IS NOT NULL"),
    )
    op.create_index(
        "ix_users_deletion_scheduled_for", "users", ["deletion_scheduled_for"], unique=False,
        postgresql_where=sa.text("deletion_scheduled_for IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_users_deletion_scheduled_for", table_name="users")
    op.drop_index("ix_users_hidden", table_name="users")
    for col in ("seller_return", "leave_reason", "deletion_scheduled_for", "deactivated_at", "hidden_at", "account_state"):
        op.drop_column("users", col)
