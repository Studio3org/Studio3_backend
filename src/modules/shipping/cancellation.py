"""Cancelling a Convelio booking when its paid order is cancelled (Convelio, 2 Dec; D2).

Convelio has no cancel API: a booking is cancelled by emailing order@convelio.com. It is free
within 48 hours of booking if nothing has moved, then a €100 minimum fee, and once a label or
pickup is booked the full cost. The platform absorbs that fee for now (D2): the artist is
neither warned nor charged.

So when a refund cancels an order whose shipment is booked with Convelio:

1. **Flag** the shipment (`provider_cancel_state = needed`) in the refund's own transaction,
   so the refund and the flag commit together. It shows in the admin Needs attention list
   with the Convelio reference and the free-until time.
2. **Email ops** (ADMIN_EMAIL) after the commit. Fails open: the flag is the record, the email
   only a nudge.
3. **Ops marks it done** from the admin console once Convelio confirms, recording any fee; the
   fee is booked through the shipping-cost ledger path, once.
"""
from __future__ import annotations

import html
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from src.modules.shipping import shipping_config
from src.shared.models.order import Order
from src.shared.models.shipment import (
    PROVIDER_CANCEL_DONE,
    PROVIDER_CANCEL_NEEDED,
    SHIPMENT_DELIVERED,
    Shipment,
)
from src.shared.models.shipping import BOOKING_BOOKED, BOOKING_BOOKING, BOOKING_UNKNOWN
from src.shared.utils.app_error import AppError
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

# `booking` and `unknown` too: the booking may exist at Convelio even though we never heard.
_MAY_BE_BOOKED = (BOOKING_BOOKED, BOOKING_BOOKING, BOOKING_UNKNOWN)
FEE_LEDGER_CHARGE = "convelio_cancel_fee"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def booked_at(shipment: Shipment) -> Optional[datetime]:
    return shipment.shipment_date or shipment.created_at


def free_until(shipment: Shipment) -> Optional[datetime]:
    """Booking + 48 hours: Convelio cancels for free until then, if nothing has moved."""
    start = booked_at(shipment)
    return start + timedelta(hours=shipping_config.FREE_CANCEL_HOURS) if start else None


def flag_if_booked(db, order: Order) -> Optional[Shipment]:
    """Call inside the transaction that cancels/refunds `order`. Returns the shipment if it
    was flagged just now; None if there is nothing to cancel or it was flagged already."""
    shipment = db.execute(
        select(Shipment).where(Shipment.order_id == order.id).with_for_update()
    ).scalar_one_or_none()
    if shipment is None or shipment.provider != "convelio":
        return None
    if shipment.booking_state not in _MAY_BE_BOOKED or shipment.status == SHIPMENT_DELIVERED:
        return None
    if shipment.provider_cancel_state:
        return None
    shipment.provider_cancel_state = PROVIDER_CANCEL_NEEDED
    shipment.provider_cancel_flagged_at = _now()
    logger.error(
        "Order %s cancelled with a Convelio booking (%s): cancel it by email to %s.",
        order.id, shipment.provider_order_ref or shipment.provider_order_id or "no reference yet",
        shipping_config.CONVELIO_ORDERS_EMAIL,
    )
    return shipment


def email_ops(order_id, shipment_id) -> bool:
    """Tell ops to email Convelio. Never raises: the flag in the console is the record."""
    from src.shared.config.database import SessionLocal
    from src.shared.notification.email_service import send_email

    to = shipping_config.admin_email()
    if not to:
        logger.warning("ADMIN_EMAIL not set; Convelio cancellation for order %s is only in /admin.",
                       order_id)
        return False
    try:
        db = SessionLocal()
        try:
            shipment = db.get(Shipment, shipment_id)
            if shipment is None:
                return False
            reference = shipment.provider_order_ref or shipment.provider_order_id or "unknown"
            until = free_until(shipment)
        finally:
            db.close()
        until_text = until.strftime("%Y-%m-%d %H:%M UTC") if until else "unknown"
        subject = f"Cancel Convelio booking {reference} (order {str(order_id)[:8]})"
        body = (
            f"<p>Order <b>{html.escape(str(order_id))}</b> was cancelled and refunded, but its "
            f"shipment is booked with Convelio.</p>"
            f"<p>Convelio reference: <b>{html.escape(reference)}</b><br>"
            f"Free to cancel until: <b>{until_text}</b> (if nothing has moved; after that a "
            f"€100 minimum fee, or the full cost once a label or pickup is booked).</p>"
            f"<p>Email <a href=\"mailto:{shipping_config.CONVELIO_ORDERS_EMAIL}\">"
            f"{shipping_config.CONVELIO_ORDERS_EMAIL}</a> to cancel it, then mark it "
            f"\"Cancelled with Convelio\" in the admin console (Needs attention) and record any "
            f"fee.</p>"
        )
        return send_email(to, subject, body)
    except Exception:  # noqa: BLE001 — fail open
        logger.exception("Convelio cancellation email for order %s failed", order_id)
        return False


def mark_cancelled(order_id: uuid.UUID, admin_id: uuid.UUID, fee_cents: Optional[int]) -> dict:
    """Ops confirms Convelio cancelled the booking. Idempotent: a second call changes nothing
    and books no second fee."""
    from src.modules.payments import money
    from src.shared.config.database import SessionLocal

    if fee_cents is not None and fee_cents < 0:
        raise AppError("The fee can't be negative.", 400)
    db = SessionLocal()
    try:
        order = db.get(Order, order_id)
        shipment = db.execute(
            select(Shipment).where(Shipment.order_id == order_id).with_for_update()
        ).scalar_one_or_none()
        if order is None:
            raise AppError("Order not found.", 404)
        if shipment is None or not shipment.provider_cancel_state:
            raise AppError("This order has no Convelio booking waiting to be cancelled.", 409)
        if shipment.provider_cancel_state == PROVIDER_CANCEL_DONE:
            return {"status": "already_done", "feeCents": shipment.provider_cancel_fee_cents or 0}
        fee = int(fee_cents or 0)
        shipment.provider_cancel_state = PROVIDER_CANCEL_DONE
        shipment.provider_cancelled_at = _now()
        shipment.provider_cancel_fee_cents = fee
        shipment.provider_cancelled_by_admin_id = admin_id
        if fee > 0:
            money.book_shipping_cost(db, order, fee, commit=False, charge=FEE_LEDGER_CHARGE)
        db.commit()
        return {"status": "done", "feeCents": fee}
    finally:
        db.close()


def view(shipment: Optional[Shipment]) -> Optional[dict]:
    """For the admin console: what to cancel, and by when it is free."""
    if shipment is None or not shipment.provider_cancel_state:
        return None
    until = free_until(shipment)
    return {
        "state": shipment.provider_cancel_state,
        "reference": shipment.provider_order_ref or shipment.provider_order_id,
        "flaggedAt": shipment.provider_cancel_flagged_at.isoformat()
        if shipment.provider_cancel_flagged_at else None,
        "freeUntil": until.isoformat() if until else None,
        "cancelledAt": shipment.provider_cancelled_at.isoformat()
        if shipment.provider_cancelled_at else None,
        "feeCents": shipment.provider_cancel_fee_cents,
        "email": shipping_config.CONVELIO_ORDERS_EMAIL,
    }
