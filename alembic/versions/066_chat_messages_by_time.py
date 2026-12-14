"""Chat messages indexed by conversation and time.

Revision ID: 066_chat_messages_by_time
Revises: 065_shipment_convelio_cancel

Opening a chat reads its newest messages, and the Messages list and the unread badge read each
chat's last one. With only `conversation_id` indexed, Postgres fetched every message of the
chat and sorted them for each read; this index hands them over newest first.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "066_chat_messages_by_time"
down_revision: Union[str, None] = "065_shipment_convelio_cancel"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_chat_messages_conversation_created",
        "chat_messages",
        ["conversation_id", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_chat_messages_conversation_created", table_name="chat_messages")
