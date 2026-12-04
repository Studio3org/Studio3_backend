"""B44: every answer to "What brings you to Studio 3?".

Revision ID: 063_user_roles
Revises: 062_media_sizes

A list of roles (strings from ALLOWED_ROLES) beside the main `role`. Null for accounts from
before, read as [role]. See src/modules/user/onboarding_roles.py.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "063_user_roles"
down_revision: Union[str, None] = "062_media_sizes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("roles", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "roles")
