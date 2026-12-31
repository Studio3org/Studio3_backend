"""Shipping endpoints (Phase 8).

* `POST /api/pieces/:id/shipping-quotes` — a Convelio quote to one of the buyer's addresses.
* `GET  /api/shipping-quotes/:id` — re-read it (a pending custom quote becomes ready).
* `GET  /api/pieces/:id/shipping-estimate?zip=&state=` — the piece page's range (B19).
* `GET  /api/pieces/:id/checkout-estimate?zip=&state=&city=` — the Apple Pay sheet's totals (B60).
* `GET|PUT /api/user/me/pickup-address` — the artist's studio pickup address (B31), private.
"""
import uuid

from flask import g, request

from src.modules.shipping import convelio_mapper, quote_service, shipping_config
from src.shared.config.database import SessionLocal
from src.shared.models.address import Address
from src.shared.models.shipping import ShippingQuote
from src.shared.models.user import User
from src.shared.utils.app_error import AppError
from src.modules.pieces.pieces_dao import get_piece


def _uuid(raw, what):
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        raise AppError(f"Invalid {what} id.", 400) from None


def _me(db):
    return db.get(User, uuid.UUID(g.user["id"]))


def create_quote(piece_id: str):
    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        buyer = _me(db)
        piece = get_piece(db, _uuid(piece_id, "piece"))
        if piece is None:
            raise AppError("Piece not found.", 404)
        if piece.user_id == buyer.id:
            raise AppError("This is your own piece.", 400)
        address = db.get(Address, _uuid(body.get("addressId"), "address"))
        if address is None or address.user_id != buyer.id:
            raise AppError("Address not found.", 404)
        insurance = body.get("insurance")
        quote = quote_service.request_quote(
            db, piece=piece, buyer=buyer, address=address,
            speed=(body.get("speed") or "regular_speed").strip(),
            delivery_type=(body.get("deliveryType") or "curbside").strip(),
            insurance=None if insurance is None else bool(insurance),
        )
        return quote_service.quote_to_dict(quote), 201
    finally:
        db.close()


def get_quote(quote_id: str):
    db = SessionLocal()
    try:
        quote = db.get(ShippingQuote, _uuid(quote_id, "quote"))
        if quote is None or quote.buyer_id != uuid.UUID(g.user["id"]):
            raise AppError("Shipping quote not found.", 404)
        return quote_service.quote_to_dict(quote), 200
    finally:
        db.close()


def estimate(piece_id: str):
    db = SessionLocal()
    try:
        piece = get_piece(db, _uuid(piece_id, "piece"))
        if piece is None:
            raise AppError("Piece not found.", 404)
        zip_code = (request.args.get("zip") or "").strip()[:10] or None
        state = (request.args.get("state") or "").strip()[:2].upper() or None
        result = quote_service.estimate(db, piece, postcode=zip_code, state=state)
        result["live"] = shipping_config.enabled()
        return result, 200
    finally:
        db.close()


def checkout_estimate_body(estimate: dict, *, artwork_cents: int, insurance: bool,
                           tax_for) -> dict:
    """B60: what the Apple Pay sheet shows while the buyer picks an address there.

    Apple Pay hands the app only the city, state and ZIP until the buyer pays, so the real
    Convelio quote (which needs the street, a name and a phone) comes after. This is the
    piece page's estimate plus the tax on it. `exact` is true only for a Convelio estimate,
    the figure the quote normally comes back at; a range (`table`), `on_request` or no
    estimate leaves shipping null and the app marks the sheet's amount as pending. Insurance
    is never priced before the quote, so it's only said whether it will be added."""
    shipping_cents = None
    exact = False
    if estimate.get("available") and estimate.get("highCents") is not None:
        shipping_cents = int(estimate["highCents"])
        exact = estimate.get("source") == "convelio"
    tax_cents = tax_for(shipping_cents or 0)
    return {
        "artworkCents": artwork_cents,
        "shippingCents": shipping_cents,
        "shippingExact": exact,
        "shippingSource": estimate.get("source"),
        "message": estimate.get("message") or estimate.get("reason"),
        "insurance": insurance,
        "insuranceCents": None,
        "taxCents": tax_cents,
        "totalCents": artwork_cents + (shipping_cents or 0) + tax_cents,
        "currency": "USD",
    }


def checkout_estimate(piece_id: str):
    """`GET /api/pieces/:id/checkout-estimate?zip=&state=&city=&country=` (B60)."""
    from src.modules.pieces import listing_rules
    from src.shared.config import tax_service

    db = SessionLocal()
    try:
        buyer = _me(db)
        piece = get_piece(db, _uuid(piece_id, "piece"))
        if piece is None:
            raise AppError("Piece not found.", 404)
        if piece.user_id == buyer.id:
            raise AppError("This is your own piece.", 400)
        listing_rules.assert_purchasable_fixed(piece)
        if not piece.price_cents:
            raise AppError("This piece has no price set.", 400)
        country = (request.args.get("country") or "US").strip().upper()
        if country not in ("US", "USA"):
            raise AppError("Shipping is US only for now.", 400)
        zip_code = (request.args.get("zip") or "").strip()[:10] or None
        state = (request.args.get("state") or "").strip()[:2].upper() or None
        city = (request.args.get("city") or "").strip()[:80] or None
        estimate = quote_service.estimate(db, piece, postcode=zip_code, state=state)
        artwork_cents = int(piece.price_cents)
        place = {"line1": None, "line2": None, "city": city, "state": state, "zip": zip_code,
                 "country": "US"}

        def tax_for(shipping_cents: int) -> int:
            tax, _ = tax_service.compute(artwork_cents=artwork_cents, shipping_cents=shipping_cents,
                                         address=place, reference=str(piece.id))
            return int(tax)

        body = checkout_estimate_body(estimate, artwork_cents=artwork_cents,
                                      insurance=shipping_config.enabled()
                                      and shipping_config.insurance_default(),
                                      tax_for=tax_for)
        body["live"] = shipping_config.enabled()
        return body, 200
    finally:
        db.close()


def get_pickup_address():
    db = SessionLocal()
    try:
        me = _me(db)
        address = db.get(Address, me.pickup_address_id) if me.pickup_address_id else None
        return {"pickupAddress": _address(address)}, 200
    finally:
        db.close()


def set_pickup_address():
    """B31: one of the artist's own US addresses, with a phone Convelio can call."""
    body = request.get_json(silent=True) or {}
    db = SessionLocal()
    try:
        me = _me(db)
        raw = body.get("addressId")
        if raw in (None, ""):
            me.pickup_address_id = None
            db.commit()
            return {"pickupAddress": None}, 200
        address = db.get(Address, _uuid(raw, "address"))
        if address is None or address.user_id != me.id:
            raise AppError("Address not found.", 404)
        if (address.country or "").upper() != "US":
            raise AppError("Pickup addresses are US only for now.", 400)
        if not convelio_mapper.phone_e164(address.phone):
            raise AppError("Add a phone number to this address: the courier calls it to arrange pickup.", 400)
        me.pickup_address_id = address.id
        db.commit()
        return {"pickupAddress": _address(address)}, 200
    finally:
        db.close()


def _address(address):
    if address is None:
        return None
    return {"id": str(address.id), "firstName": address.first_name, "lastName": address.last_name,
            "phone": address.phone, "line1": address.line1, "line2": address.line2,
            "city": address.city, "state": address.state, "zip": address.zip,
            "country": address.country}


def readiness(db, piece) -> dict:
    """For the piece's owner: what's missing before it can ship through Convelio."""
    missing = convelio_mapper.missing_for_piece(piece)
    owner = db.get(User, piece.user_id)
    if not getattr(owner, "pickup_address_id", None):
        missing.append("pickup address")
    return {"ready": not missing, "missing": missing}
