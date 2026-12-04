"""B40: small versions of every uploaded photo.

Revision ID: 062_media_sizes
Revises: 061_auction_auto_checkout

One row per original photo key: whether its 480 and 1080 wide JPEGs are made, and their keys.
See src/shared/models/media_size.py.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "062_media_sizes"
down_revision: Union[str, None] = "061_auction_auto_checkout"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "media_sizes",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("sizes", postgresql.JSONB(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('pending','done','skipped','failed')", name="ck_media_sizes_status"),
    )


def downgrade() -> None:
    op.drop_table("media_sizes")
