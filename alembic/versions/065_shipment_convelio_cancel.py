"""A paid order cancelled after its Convelio booking: the booking to cancel by email.

Revision ID: 065_shipment_convelio_cancel
Revises: 064_dispute_details

Convelio cancels only by email (order@convelio.com): free within 48 hours of booking if nothing
has moved, then a fee (2 Dec). When a refund cancels an order whose shipment is booked, the
shipment is flagged `needed` for ops; ops marks it `done` from the admin console and records
any fee, which the platform absorbs (D2).

Separate columns, not a new `booking_state`: the booking job and Convelio's webhooks write
`booking_state`, and must not be able to clear the flag by writing over it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "065_shipment_convelio_cancel"
down_revision: Union[str, None] = "064_dispute_details"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("shipments", sa.Column("provider_cancel_state", sa.String(12), nullable=True))
    op.add_column("shipments", sa.Column("provider_cancel_flagged_at",
                                         sa.DateTime(timezone=True), nullable=True))
    op.add_column("shipments", sa.Column("provider_cancelled_at",
                                         sa.DateTime(timezone=True), nullable=True))
    op.add_column("shipments", sa.Column("provider_cancel_fee_cents", sa.Integer(), nullable=True))
    op.add_column("shipments", sa.Column(
        "provider_cancelled_by_admin_id", postgresql.UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    ))


def downgrade() -> None:
    op.drop_column("shipments", "provider_cancelled_by_admin_id")
    op.drop_column("shipments", "provider_cancel_fee_cents")
    op.drop_column("shipments", "provider_cancelled_at")
    op.drop_column("shipments", "provider_cancel_flagged_at")
    op.drop_column("shipments", "provider_cancel_state")
