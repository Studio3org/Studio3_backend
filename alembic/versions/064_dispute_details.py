"""Damage reports: what kind of problem, the photos, and how long after delivery.

Revision ID: 064_dispute_details
Revises: 063_user_roles

Convelio's insurance (2 Dec) needs damage reported within 48 hours of delivery, with photos of
the damage and of the packaging inside and out. A report after that is still accepted (D3) but
flagged late for ops, which `reported_hours_after_delivery` lets the console show.

Rows from before read as kind `other` with no photos, so nothing needs backfilling.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "064_dispute_details"
down_revision: Union[str, None] = "063_user_roles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("disputes", sa.Column("kind", sa.String(16), nullable=False,
                                        server_default="other"))
    op.add_column("disputes", sa.Column("photo_urls", postgresql.JSONB(), nullable=False,
                                        server_default=sa.text("'[]'::jsonb")))
    op.add_column("disputes", sa.Column("reported_hours_after_delivery", sa.Numeric(10, 2),
                                        nullable=True))


def downgrade() -> None:
    op.drop_column("disputes", "reported_hours_after_delivery")
    op.drop_column("disputes", "photo_urls")
    op.drop_column("disputes", "kind")
