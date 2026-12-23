"""Orders controller — checkout, delivery confirmation, and dispute reporting.

Payment capture itself is webhook-driven (src/modules/payments); nothing here marks an
order paid when Stripe is configured.
"""
import os
import uuid
from datetime import datetime, timezone

from flask import request, g
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.config.stripe_client import stripe_configured
from src.shared.models.auction import (
    AUCTION_AWAITING_PAYMENT,
    HOLD_CAPTURED,
)
from src.shared.models.dispute import Dispute, DISPUTE_OPEN
from src.shared.models.payout import Payout, PAYOUT_PENDING
from src.shared.models.user import User
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.shared.utils.logger import get_logger
from src.modules.user.user_dao import get_user_by_id
from src.modules.pieces.pieces_dao import get_piece
from src.modules.addresses import addresses_dao
from src.modules.orders import orders_dao
from src.modules.pieces import listing_rules, piece_state
from src.modules.bids import auction_dao, auction_winner, bid_dao
from src.modules.orders.shipping import SHIPPING_RATES_CENTS
from src.modules.notifications import notifications_dao
from src.modules.payments import money
from src.modules.orders import stale_orders

logger = get_logger(__name__)

# Transitions a buyer or seller may drive directly through PATCH /orders/:id. Everything
# else — paid, failed, refunded, awaiting_confirmation, completed, disputed — is
# money-affecting and is driven only by webhooks or internal service calls (NFR-1), going
# through orders_dao.transition_order().
CLIENT_DRIVEN_TRANSITIONS = {"cancelled"}


def _price_shipping(db, body: dict, *, buyer, piece, address, artwork_cents: int) -> dict:
    """Shipping, insurance and tax for a checkout (Phase 8).

    Convelio on: the buyer pays the stored quote (`quoteId`); the app never sends a price. A
    piece collected in the room at an event ("pickup") ships nothing. Convelio off: the flat
    rates, as before, so installed apps keep working. Insurance is folded into
    `shipping_cents` (and noted in `insurance_cents`), so the order's parts still add up to
    its total and the ledger books it as shipping."""
    from src.modules.shipping import quote_service, shipping_config
    from src.shared.config import tax_service

    method = (body.get("shippingMethod") or "").strip().lower()
    quote = None
    if shipping_config.enabled() and method not in ("pickup",):
        if not body.get("quoteId"):
            raise AppError("Get a shipping quote for this address first (quoteId).", 400)
        quote = quote_service.buyable(db, body.get("quoteId"), buyer, piece)
        if quote.address_id != address.id:
            raise AppError("That shipping quote is for a different address.", 409)
        shipping_cents = quote.total_cents
        insurance_cents = int(quote.insurance_cents or 0) if quote.insurance else 0
        method = quote.shipping_speed
    elif method == "pickup":
        if not _is_event_pickup(db, piece):
            raise AppError("This piece isn't collected at an event; choose shipping.", 400)
        shipping_cents, insurance_cents = 0, 0
    else:
        if method not in SHIPPING_RATES_CENTS:
            raise AppError(f"shippingMethod must be one of: {', '.join(SHIPPING_RATES_CENTS)}", 400)
        shipping_cents, insurance_cents = SHIPPING_RATES_CENTS[method], 0
    snapshot = addresses_dao.address_snapshot(address)
    tax, calculation_id = tax_service.compute(artwork_cents=artwork_cents, shipping_cents=shipping_cents,
                                              address=snapshot, reference=str(piece.id))
    return {"method": method, "shipping_cents": shipping_cents, "insurance_cents": insurance_cents,
            "tax_cents": tax, "tax_calculation_id": calculation_id, "quote": quote,
            "snapshot": snapshot}


def _is_event_pickup(db, piece) -> bool:
    from src.shared.models.event import EVENT_PUBLISHED, Event, EventPiece

    return db.execute(
        select(EventPiece.id).join(Event, Event.id == EventPiece.event_id).where(
            EventPiece.piece_id == piece.id, EventPiece.delivery_mode == "pickup",
            Event.status == EVENT_PUBLISHED,
        ).limit(1)
    ).first() is not None


def _stamp(order, priced: dict) -> None:
    quote = priced["quote"]
    order.insurance_cents = priced["insurance_cents"]
    order.tax_calculation_id = priced["tax_calculation_id"]
    if quote is not None:
        order.shipping_quote_id = quote.id
        order.delivery_type = quote.delivery_type


def get_shipping_quote(piece_id: str):
    db = SessionLocal()
    try:
        piece = get_piece(db, parse_uuid(piece_id, "Piece not found."))
        if not piece:
            raise AppError("Piece not found.", 404)
        from src.modules.shipping import shipping_config
        from src.shared.models.shipping import DELIVERY_TYPES, SHIPPING_SPEEDS

        if shipping_config.enabled():
            # Phase 8: live Convelio quotes — POST /pieces/:id/shipping-quotes with an address.
            return {"methods": [], "live": True, "speeds": list(SHIPPING_SPEEDS),
                    "deliveryTypes": list(DELIVERY_TYPES),
                    "insuranceDefault": shipping_config.insurance_default(),
                    # Per speed: {label, minBusinessDays, maxBusinessDays} (Convelio, 2 Dec).
                    "transit": shipping_config.transit_by_speed(),
                    "quoteValidHours": shipping_config.quote_valid_hours()}, 200
        methods = [{"id": method, "cents": cents} for method, cents in SHIPPING_RATES_CENTS.items()]
        return {"methods": methods, "live": False}, 200
    finally:
        db.close()


def collect(piece_id: str):
    body = request.get_json() or {}
    address_id = body.get("addressId")
    if not address_id:
        raise AppError("addressId is required.", 400)
    db = SessionLocal()
    try:
        buyer = get_user_by_id(db, uuid.UUID(g.user["id"]))
        piece = get_piece(db, parse_uuid(piece_id, "Piece not found."))
        if not piece:
            raise AppError("Piece not found.", 404)
        if piece.user_id == buyer.id:
            raise AppError("Cannot purchase your own piece.", 400)
        # Collect again after closing the payment sheet: release this buyer's own unpaid order
        # for the piece first (Stripe confirms nothing was paid), so it isn't "reserved" by them.
        if piece.listing_type == "fixed":
            stale_orders.release_buyers_unpaid_order(db, buyer.id, piece.id)
            db.refresh(piece)
        # Checked here as well as inside create_order, which is authoritative under the row
        # lock. Doing it up front means an auction gets the right error ("place a bid
        # instead") rather than whatever the next unrelated check happens to fail on — the
        # address lookup below would otherwise report "Address not found" for a piece that
        # was never purchasable in the first place.
        listing_rules.assert_purchasable_fixed(piece)
        if not piece.price_cents:
            raise AppError("This piece has no price set.", 400)

        address = addresses_dao.get_address(db, parse_uuid(address_id, "Address not found."))
        if not address or address.user_id != buyer.id:
            raise AppError("Address not found.", 404)

        artwork_cents = piece.price_cents
        priced = _price_shipping(db, body, buyer=buyer, piece=piece, address=address,
                                 artwork_cents=artwork_cents)
        shipping_cents, tax_cents = priced["shipping_cents"], priced["tax_cents"]
        total_cents = artwork_cents + shipping_cents + tax_cents

        order = orders_dao.create_order(
            db,
            buyer_id=buyer.id,
            seller_id=piece.user_id,
            piece=piece,
            shipping_method=priced["method"],
            address_snapshot=priced["snapshot"],
            artwork_cents=artwork_cents,
            shipping_cents=shipping_cents,
            tax_cents=tax_cents,
            total_cents=total_cents,
        )
        _stamp(order, priced)  # Phase 8: quote, delivery type, insurance, tax calculation
        db.commit()
        # The client secret comes from POST /orders/<id>/create-payment-intent, not from
        # here. This response used to carry a permanently null clientSecret with a comment
        # claiming payments were unbuilt, which read as though checkout was a stub.
        return orders_dao.order_to_dict(db, order), 201
    finally:
        db.close()


def auction_checkout(piece_id: str):
    """The winning bidder supplies delivery details and settles the remainder.

    Two things make this different from collect(), and both come from the auction having
    already taken money:

    * **The winner is read from the auction, not derived.** It used to be "the highest
      active bid", which returns nothing at all once the close has marked that bid `won` —
      so every auction winner was told they were not the winner. It also cannot express a
      cascade, where the winner is whichever bidder's card actually worked.
    * **The hammer price is already paid.** Closing the auction captured the winner's hold,
      so this order is raised with `prepaid_cents` set and the payment intent covers only
      shipping and tax. Pricing the intent at the full total charged the artwork twice.
    """
    body = request.get_json() or {}
    address_id = body.get("addressId")
    if not address_id:
        raise AppError("addressId is required.", 400)
    db = SessionLocal()
    try:
        buyer = get_user_by_id(db, uuid.UUID(g.user["id"]))
        piece = get_piece(db, parse_uuid(piece_id, "Piece not found."))
        if not piece:
            raise AppError("Piece not found.", 404)
        if piece.status != "auction_won":
            raise AppError("This auction hasn't ended yet or has already been claimed.", 409)

        auction = auction_dao.get_settling_auction(db, piece.id)
        if auction is None:
            raise AppError("This auction is no longer open for checkout.", 409)
        if auction.status == AUCTION_AWAITING_PAYMENT:
            # The close could not take their money. Sending them to checkout would create an
            # order for a sale that has not been paid for at all.
            raise AppError(
                "Your payment for this piece hasn't gone through yet. Update your card first.",
                409,
            )

        winning = auction_winner.winning_bid(db, auction)
        if not winning or winning.bidder_id != buyer.id:
            raise AppError("Only the winning bidder can complete this purchase.", 403)

        address = addresses_dao.get_address(db, parse_uuid(address_id, "Address not found."))
        if not address or address.user_id != buyer.id:
            raise AppError("Address not found.", 404)

        order = create_winner_order(db, piece=piece, buyer=buyer, winning=winning, address=address,
                                    body=body)
        total_cents, prepaid_cents = order.total_cents, order.prepaid_cents

        # PAY-3: the auction stays `awaiting_winner` until this order is paid (the webhook
        # marks it sold). Marking it sold here meant an abandoned checkout stranded the winner:
        # the order was swept, the piece delisted, and their captured hammer price stuck.
        db.commit()

        result = orders_dao.order_to_dict(db, order)
        result["balanceDueCents"] = total_cents - prepaid_cents
        result["prepaidCents"] = prepaid_cents
        return result, 201
    finally:
        db.close()


def create_winner_order(db, *, piece, buyer, winning, address, body: dict):
    """The auction winner's order: the hammer price already collected (prepaid), plus
    shipping, insurance and tax. Shared by the auction checkout and Phase 7b's automatic
    checkout. Caller commits."""
    artwork_cents = winning.amount_cents
    priced = _price_shipping(db, body, buyer=buyer, piece=piece, address=address,
                             artwork_cents=artwork_cents)
    shipping_cents, tax_cents = priced["shipping_cents"], priced["tax_cents"]
    # What the close already collected. Read from the hold rather than assumed to be the bid
    # amount: a capture is the only thing that proves the money actually arrived.
    hold = bid_dao.hold_for_bid(db, winning.id)
    prepaid = hold if hold is not None and hold.status == HOLD_CAPTURED else None
    order = orders_dao.create_auction_order(
        db,
        buyer_id=buyer.id,
        seller_id=piece.user_id,
        piece=piece,
        winning_bid_id=winning.id,
        shipping_method=priced["method"],
        address_snapshot=priced["snapshot"],
        artwork_cents=artwork_cents,
        shipping_cents=shipping_cents,
        tax_cents=tax_cents,
        total_cents=artwork_cents + shipping_cents + tax_cents,
        prepaid_cents=prepaid.amount_cents if prepaid else 0,
        prepaid_fee_cents=(prepaid.capture_fee_cents or 0) if prepaid else 0,
        prepaid_reference=prepaid.stripe_payment_intent_id if prepaid else None,
    )
    _stamp(order, priced)  # Phase 8: quote, delivery type, insurance, tax calculation
    return order


def confirm(order_id: str):
    """Legacy checkout confirm.

    With Stripe configured this is a read-only status report — the webhook is what marks an
    order paid, never a client call (NFR-1). Without Stripe configured it keeps the
    original dev-mode auto-succeed so local testing works without keys.
    """
    db = SessionLocal()
    try:
        buyer_id = uuid.UUID(g.user["id"])
        order = orders_dao.get_order(db, parse_uuid(order_id, "Order not found."))
        if not order or order.buyer_id != buyer_id:
            raise AppError("Order not found.", 404)

        if os.getenv("STRIPE_SECRET_KEY"):
            result = orders_dao.order_to_dict(db, order)
            result["paid"] = order.status not in ("pending_payment", "failed", "cancelled")
            return result, 200

        if order.status != "pending_payment":
            raise AppError("This order has already been processed.", 409)

        # Dev mode: no payment provider configured — auto-succeed so the rest of the
        # order lifecycle (inventory lock, history, notifications) is testable today.
        settle_paid_without_stripe(db, order)
        result = orders_dao.order_to_dict(db, order)
        result["devMode"] = True
        return result, 200
    finally:
        db.close()


def settle_paid_without_stripe(db, order) -> None:
    """Mark an order paid with no payment provider (development): the same steps the Stripe
    webhook takes — order paid, auction sold, courier queued, piece sold, payout row, ledger —
    then the buyer and seller are told. Shared by the confirm endpoint and Phase 7b's
    automatic charge after an auction win.

    Also used in production for an auction order with nothing left to pay (the hammer price
    was captured at close). What production must never do is settle an order because Stripe
    is missing: that fails here instead of handing out free artwork. (Production also refuses
    to start without the key; this is the second lock.)"""
    if not stripe_configured() and (os.getenv("FLASK_ENV") or "").strip().lower() == "production":
        raise AppError("Payments are not configured.", 503, is_operational=False)
    orders_dao.transition_order(db, order, "paid", commit=False)
    auction_dao.mark_sold_for_order(db, order)  # PAY-3: sold only once paid
    from src.modules.shipping import booking_service

    booking_service.queue_after_payment(db, order)  # Phase 8 (D-5)
    for item in orders_dao.list_items(db, order.id):
        piece = get_piece(db, item.piece_id)
        if piece:
            piece_state.transition_piece(
                db, piece, piece_state.SOLD, allowed_from={piece_state.RESERVED}, commit=False,
            )
    # Dev mode still books the ledger and creates the payout row, so the rest of the escrow
    # flow (release, refund) is exercisable without Stripe keys.
    db.add(Payout(id=uuid.uuid4(), order_id=order.id, seller_id=order.seller_id,
                  status=PAYOUT_PENDING, idempotency_key=f"payout:{order.id}"))
    money.book_order_paid(db, order, stripe_fee_cents=0, commit=False)
    db.commit()
    db.refresh(order)
    # The seller hears `sale`, the buyer `purchase` (BACKEND_CHANGES B14).
    from src.modules.orders import order_notices

    order_notices.notify_paid(db, order)


def _require_participant(order, user_id):
    if not order or (order.buyer_id != user_id and order.seller_id != user_id):
        raise AppError("Order not found.", 404)


def confirm_received(order_id: str):
    """Collector confirms the artwork arrived — the sole happy-path payout trigger.

    Only the buyer can call this. It is what releases the artist's money, so allowing the
    seller (or an automatic timeout) to do it would defeat holding the funds at all.
    """
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        order = orders_dao.get_order_for_update(db, parse_uuid(order_id, "Order not found."))
        if not order or order.buyer_id != user_id:
            raise AppError("Order not found.", 404)
        if order.status == "completed":
            return orders_dao.order_to_dict(db, order), 200  # idempotent double-tap
        if order.status != "awaiting_confirmation":
            raise AppError(
                "This order isn't awaiting confirmation yet.", 409
            )

        order.received = True
        order.received_at = datetime.now(timezone.utc)
        orders_dao.transition_order(db, order, "completed", commit=False)
        db.commit()
        db.refresh(order)
    finally:
        db.close()

    # Payout runs after the status commit, deliberately: it makes an external Stripe call,
    # and a failure there must leave the order completed (the artwork did arrive) with the
    # payout retryable from the admin queue, not roll back the collector's confirmation.
    from src.modules.payments import payouts_service

    payouts_service.release_payout_for_order(parse_uuid(order_id, "Order not found."))

    db = SessionLocal()
    try:
        order = orders_dao.get_order(db, parse_uuid(order_id, "Order not found."))
        return orders_dao.order_to_dict(db, order), 200
    finally:
        db.close()


def report_issue(order_id: str):
    """Collector reports a problem instead of confirming — blocks payout, opens a dispute
    for ops to resolve manually.

    Optional (064): `kind` (damaged / not_arrived / other, default other) and up to 10
    `photoUrls` from our own media storage; `damaged` needs photos (Convelio's insurance). The
    hours since delivery are recorded; past 48 the report is still accepted, flagged late."""
    body = request.get_json() or {}
    reason = (body.get("reason") or "").strip()
    if not reason:
        raise AppError("Tell us what went wrong so we can help.", 400)
    if len(reason) > 2000:
        raise AppError("Please keep the description under 2000 characters.", 400)

    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        order = orders_dao.get_order_for_update(db, parse_uuid(order_id, "Order not found."))
        if not order or order.buyer_id != user_id:
            raise AppError("Order not found.", 404)
        if order.status == "disputed":
            return orders_dao.order_to_dict(db, order), 200
        if order.status not in ("shipped", "awaiting_confirmation", "paid"):
            raise AppError(f"Can't report an issue on a {order.status} order.", 409)
        from src.modules.shipments import shipments_dao
        from src.modules.shipping import damage_claims

        buyer = get_user_by_id(db, user_id)
        kind, photo_urls = damage_claims.validate(body, buyer.username)
        shipment = shipments_dao.get_shipment(db, order.id)
        hours = damage_claims.hours_after_delivery(shipment.delivered_at if shipment else None)

        existing = db.execute(
            select(Dispute).where(Dispute.order_id == order.id)
        ).scalar_one_or_none()
        if not existing:
            db.add(
                Dispute(
                    id=uuid.uuid4(),
                    order_id=order.id,
                    opened_by_id=user_id,
                    reason=reason,
                    status=DISPUTE_OPEN,
                    kind=kind,
                    photo_urls=photo_urls,
                    reported_hours_after_delivery=hours,
                )
            )
        orders_dao.transition_order(db, order, "disputed", commit=False)
        db.commit()
        db.refresh(order)

        # No scheduler exists in this codebase, so the admin queue is the alert: notify any
        # admin so a disputed order can't sit unseen.
        try:
            for admin in db.execute(select(User).where(User.is_admin.is_(True))).scalars():
                notifications_dao.create_and_push(
                    db,
                    user_id=admin.id,
                    type="system",
                    actor_id=user_id,
                    target_type="order",
                    target_id=order.id,
                    payload={"reason": reason, "kind": kind,
                             "late": damage_claims.is_late(hours)},
                    title="Order disputed",
                    body=f"A collector reported an issue on order {str(order.id)[:8]}",
                )
        except Exception as e:
            logger.warning("Admin dispute notification failed for %s: %s", order.id, e)

        return orders_dao.order_to_dict(db, order), 200
    finally:
        db.close()


def get_detail(order_id: str):
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        order = orders_dao.get_order(db, parse_uuid(order_id, "Order not found."))
        _require_participant(order, user_id)
        return orders_dao.order_to_dict(db, order), 200
    finally:
        db.close()


def patch(order_id: str):
    body = request.get_json() or {}
    new_status = (body.get("status") or "").strip().lower()
    if not new_status:
        raise AppError("status is required.", 400)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        # Locked: cancellation races a payment webhook that may be flipping the same order
        # to paid right now.
        order = orders_dao.get_order_for_update(db, parse_uuid(order_id, "Order not found."))
        _require_participant(order, user_id)

        if new_status not in CLIENT_DRIVEN_TRANSITIONS:
            # Shipment status is now ops-driven (POST/PATCH /orders/:id/shipment) and all
            # payment-affecting transitions are webhook-driven, so there is nothing else a
            # buyer or seller may set here directly.
            raise AppError(f"Status '{new_status}' cannot be set directly.", 403)

        if order.status == "pending_payment":
            # Nothing has been paid — unless Stripe is charging the card right now. Ask it to
            # cancel the payment first and let its answer decide; cancelling on our own say-so
            # is how a buyer ended up charged for an order we had already called off (PAY-1).
            if not stale_orders.stripe_agrees_unpaid(order):
                raise AppError(
                    "This payment is already going through. Check back in a moment.", 409
                )
            orders_dao.transition_order(db, order, "cancelled", commit=False)
            orders_dao.release_pieces(db, order, commit=False)
            db.commit()
            db.refresh(order)
            return orders_dao.order_to_dict(db, order), 200

        if order.status != "paid":
            raise AppError(f"Cannot cancel an order in status '{order.status}'.", 409)
        if order.seller_id != user_id:
            # Decided 9 Nov: a paid order is cancelled by the artist or by us, never the
            # buyer. A buyer with a problem reports it, which opens a dispute for ops.
            raise AppError(
                "A paid order can't be cancelled by the buyer. If something's wrong, "
                "report an issue and we'll sort it out.",
                403,
            )
    finally:
        db.close()

    # The artist calling off a paid sale: a full refund, through the same path an admin uses.
    # Outside the session above — the refund takes the order's row lock itself.
    from src.modules.payments import refunds_service
    from src.shared.models.refund import ROLE_SELLER

    refunds_service.refund_paid_order(
        parse_uuid(order_id, "Order not found."), actor_id=user_id, actor_role=ROLE_SELLER,
        reason=(body.get("reason") or "Cancelled by the artist.").strip()[:2000],
    )
    db = SessionLocal()
    try:
        return orders_dao.order_to_dict(db, orders_dao.get_order(db, parse_uuid(order_id, "Order not found."))), 200
    finally:
        db.close()


def list_my_orders():
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        before = datetime.fromisoformat(cursor) if cursor else None
        orders = orders_dao.list_buyer_orders(db, user_id, limit=limit + 1, before=before)
        has_more = len(orders) > limit
        orders = orders[:limit]
        items = orders_dao.orders_to_dicts(db, orders)
        next_cursor = orders[-1].created_at.isoformat() if has_more and orders else None
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()


def list_my_sales():
    cursor = request.args.get("cursor")
    limit = min(int(request.args.get("limit", 20)), 50)
    db = SessionLocal()
    try:
        user_id = uuid.UUID(g.user["id"])
        before = datetime.fromisoformat(cursor) if cursor else None
        orders = orders_dao.list_seller_orders(db, user_id, limit=limit + 1, before=before)
        has_more = len(orders) > limit
        orders = orders[:limit]
        items = orders_dao.orders_to_dicts(db, orders)
        next_cursor = orders[-1].created_at.isoformat() if has_more and orders else None
        return {"items": items, "nextCursor": next_cursor}, 200
    finally:
        db.close()
