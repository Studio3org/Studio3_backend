"""Day 30: the deletion job's reminder, leftovers and finish.

Revision ID: 068_account_purge
Revises: 067_account_hiding

deletion_reminded_at: the "deleted in 3 days" email went out. purge_pending: what the delete
could not finish yet (closing the Stripe payout account, deleting the Stripe customer, the
media files); the daily job retries it and the admin console lists it. purge_finished_at:
everything is gone. Accounts deleted before this have it empty, which is how the one-off
clean-up script (scripts/finish_old_deletions.py) finds them.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "068_account_purge"
down_revision: Union[str, None] = "067_account_hiding"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("deletion_reminded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("purge_pending", postgresql.JSONB(), nullable=True))
    op.add_column("users", sa.Column("purge_finished_at", sa.DateTime(timezone=True), nullable=True))
    # Orders keep the real name of a party whose account was deleted (tax records, refunds).
    op.add_column("orders", sa.Column("buyer_name_snapshot", sa.String(300), nullable=True))
    op.add_column("orders", sa.Column("seller_name_snapshot", sa.String(300), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "seller_name_snapshot")
    op.drop_column("orders", "buyer_name_snapshot")
    for col in ("purge_finished_at", "purge_pending", "deletion_reminded_at"):
        op.drop_column("users", col)
