"""Dispute — a collector-reported problem (damaged, wrong item, not received).

Distinct from a Stripe card chargeback (`charge.dispute.created`), which is the buyer's bank
clawing money back and is tracked on the order itself. This is our own in-app report, resolved
manually by an admin as either a refund or a payout release (PRD 4.7).
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Numeric, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from src.shared.config.database import Base


def utc_now():
    return datetime.now(timezone.utc)


DISPUTE_OPEN = "open"
DISPUTE_RESOLVED_REFUND = "resolved_refund"
DISPUTE_RESOLVED_RELEASE = "resolved_release"

# What the buyer says went wrong (064). `damaged` needs photos: Convelio's insurance asks for
# the damage and the packaging inside and out (2 Dec).
DISPUTE_KIND_DAMAGED = "damaged"
DISPUTE_KIND_NOT_ARRIVED = "not_arrived"
DISPUTE_KIND_OTHER = "other"
DISPUTE_KINDS = (DISPUTE_KIND_DAMAGED, DISPUTE_KIND_NOT_ARRIVED, DISPUTE_KIND_OTHER)
MAX_DISPUTE_PHOTOS = 10


class Dispute(Base):
    __tablename__ = "disputes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    opened_by_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    reason = Column(Text, nullable=False)
    kind = Column(String(16), nullable=False, default=DISPUTE_KIND_OTHER, server_default=DISPUTE_KIND_OTHER)
    photo_urls = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    # Hours between delivery and this report; null when there was no delivery on record. Over
    # 48 is late for Convelio's insurance — still accepted (D3), flagged for ops.
    reported_hours_after_delivery = Column(Numeric(10, 2), nullable=True)
    status = Column(String(24), default=DISPUTE_OPEN, nullable=False, index=True)
    # Resolution audit (FR-7.5): who resolved it, why, and when.
    resolved_by_admin_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    resolution_note = Column(Text, nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
