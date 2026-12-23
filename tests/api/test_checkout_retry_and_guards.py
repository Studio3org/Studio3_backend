"""Collect again after closing the payment sheet, and the production locks on dev payments.

A buyer who closes Stripe's sheet leaves their order `pending_payment` and the piece
`reserved`. Tapping Collect again must work for that same buyer (their unpaid order is
released once Stripe agrees nothing was paid), never for anyone else, and never while their
earlier payment is still going through.

The development shortcut that marks orders and tickets paid without Stripe must never run in
production.
"""
import pytest

from src.modules.orders import orders_controller
from src.modules.pieces import piece_state
from src.shared.models.order import Order
from src.shared.models.piece import Piece
from src.shared.utils.app_error import AppError
from tests.factories import make_address, make_order, make_piece, make_user


def _collect(client, headers, piece, address):
    return client.post(f"/api/pieces/{piece.id}/collect", headers=headers,
                       json={"addressId": str(address.id), "shippingMethod": "standard"})


def _held_by(db, buyer, *, reference="pi_open_1"):
    seller = make_user(db, seller=True)
    piece = make_piece(db, seller, price_cents=300_00, status="live")
    order = make_order(db, buyer=buyer, seller=seller, piece=piece,
                       artwork_cents=300_00, payment_reference=reference)
    piece_state.transition_piece(db, piece, piece_state.RESERVED, allowed_from={piece_state.LIVE})
    db.commit()
    return order, piece


def test_the_same_buyer_can_collect_again_after_closing_the_sheet(db, client, auth_headers, stripe_enabled):
    buyer = make_user(db)
    address = make_address(db, buyer)
    first, piece = _held_by(db, buyer)

    response = _collect(client, auth_headers(buyer), piece, address)

    assert response.status_code == 201, response.get_json()
    db.expire_all()
    assert db.get(Order, first.id).status == "cancelled"
    assert "pi_open_1" in stripe_enabled.cancelled_intents, "the old intent can never be paid now"
    new_order = db.get(Order, response.get_json()["data"]["id"])
    assert new_order.status == "pending_payment"
    assert db.get(Piece, piece.id).status == piece_state.RESERVED


def test_another_buyer_still_cannot_take_a_reserved_piece(db, client, auth_headers, stripe_enabled):
    holder, other = make_user(db), make_user(db)
    first, piece = _held_by(db, holder)
    address = make_address(db, other)

    response = _collect(client, auth_headers(other), piece, address)

    assert response.status_code in (400, 409), response.get_json()
    db.expire_all()
    assert db.get(Order, first.id).status == "pending_payment"
    assert stripe_enabled.cancelled_intents == []


def test_an_earlier_payment_still_going_through_is_left_alone(db, client, auth_headers, stripe_enabled,
                                                               monkeypatch):
    buyer = make_user(db)
    address = make_address(db, buyer)
    first, piece = _held_by(db, buyer)

    def _refuse(intent_id, **kwargs):
        raise RuntimeError("You cannot cancel this PaymentIntent because it has a status of processing.")

    monkeypatch.setattr(stripe_enabled.PaymentIntent, "cancel", _refuse)

    response = _collect(client, auth_headers(buyer), piece, address)

    assert response.status_code == 409
    assert "still going through" in response.get_json()["message"]
    db.expire_all()
    assert db.get(Order, first.id).status == "pending_payment"
    assert db.get(Piece, piece.id).status == piece_state.RESERVED


def test_production_without_stripe_never_settles_an_order(db, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    buyer = make_user(db)
    seller = make_user(db, seller=True)
    piece = make_piece(db, seller, price_cents=300_00)
    order = make_order(db, buyer=buyer, seller=seller, piece=piece, artwork_cents=300_00)

    with pytest.raises(AppError) as error:
        orders_controller.settle_paid_without_stripe(db, order)

    assert error.value.status_code == 503
    db.rollback()
    assert db.get(Order, order.id).status == "pending_payment"


def test_production_without_stripe_never_issues_paid_tickets(db, monkeypatch):
    from src.modules.events import ticketing_service
    from src.shared.models.ticketing import Ticket, TicketType
    from tests.factories import make_event

    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    host, buyer = make_user(db, seller=True), make_user(db)
    event = make_event(db, host, status="published")
    paid = TicketType(event_id=event.id, name="GA", price_cents=25_00, quantity=10, sort_order=0)
    db.add(paid)
    db.commit()

    with pytest.raises(AppError) as error:
        ticketing_service.place_order(db, event, buyer, [{"ticketTypeId": str(paid.id), "quantity": 1}], None)

    assert error.value.status_code == 503
    db.rollback()
    assert db.query(Ticket).count() == 0


def test_checkout_offers_only_cards_and_link(db, client, auth_headers, stripe_enabled):
    """Apple Pay and Google Pay reach Stripe as cards. Nothing else a Dashboard switch turns on
    (bank debits, Cash App Pay, Amazon Pay, Klarna) may appear in the card form."""
    from src.modules.events import ticketing_service
    from src.shared.models.ticketing import TicketType
    from tests.factories import make_event

    buyer = make_user(db)
    address = make_address(db, buyer)
    piece = make_piece(db, make_user(db, seller=True), price_cents=50_000, status="live")
    order = _collect(client, auth_headers(buyer), piece, address).get_json()["data"]
    response = client.post(f"/api/orders/{order['id']}/create-payment-intent", headers=auth_headers(buyer))
    assert response.status_code == 201, response.get_json()

    host = make_user(db, seller=True)
    event = make_event(db, host, status="published")
    paid = TicketType(event_id=event.id, name="GA", price_cents=25_00, quantity=10, sort_order=0)
    db.add(paid)
    db.commit()
    ticketing_service.place_order(db, event, buyer, [{"ticketTypeId": str(paid.id), "quantity": 1}], None)

    intents = list(stripe_enabled.payment_intents.values())
    assert len(intents) == 2
    for intent in intents:
        assert intent["payment_method_types"] == ["card", "link"]
        assert intent["automatic_payment_methods"] is None

