"""Phase 8: Convelio shipping (the Convelio plan's D-1 to D-12, B19, B31, B32), against a fake
Convelio that answers like the v2 API."""
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from src.modules.shipping import booking_service, shipping_jobs
from src.shared.models.notification import Notification
from src.shared.models.order import Order
from src.shared.models.shipment import Shipment
from src.shared.models.shipping import ProviderWebhookEvent, ShippingQuote
from tests.convelio_fixtures import KEY, signed_webhook  # noqa: F401
from tests.factories import make_address, make_piece, make_user
from tests.helpers import assert_ledger_balanced

def _shippable(db, *, price=3000_00):
    artist = make_user(db, seller=True)
    studio = make_address(db, artist, city="Brooklyn", state="NY", zip="11201", phone="(718) 555-0100")
    artist.pickup_address_id = studio.id
    piece = make_piece(db, artist, price_cents=price, status="live", package_length_cm=102,
                       package_width_cm=77, package_height_cm=11, weight_kg=5.4, title="Tide", medium="Oil on canvas")
    db.commit()
    return artist, piece


def _buyer(db):
    buyer = make_user(db)
    address = make_address(db, buyer, city="Los Angeles", state="CA", zip="90049")
    db.commit()
    return buyer, address


def _quote(client, auth, piece, address, **body):
    return client.post(f"/api/pieces/{piece.id}/shipping-quotes", headers=auth,
                       json={"addressId": str(address.id), **body})


def _notes(db, user, type_):
    return db.execute(select(Notification).where(Notification.user_id == user.id,
                                                 Notification.type == type_)).scalars().all()


# --- quotes ----------------------------------------------------------------------------------

def test_a_quote_sends_convelio_the_piece_and_both_addresses_as_it_expects(db, client, auth_headers, convelio):
    _, piece = _shippable(db)
    buyer, address = _buyer(db)

    response = _quote(client, auth_headers(buyer), piece, address, speed="express", deliveryType="white_glove")

    assert response.status_code == 201, response.get_json()
    data = response.get_json()["data"]
    assert (data["shippingCents"], data["insuranceCents"], data["totalShippingCents"]) == (340_00, 25_00, 365_00)
    sent = convelio.quotes[0]
    item = sent["pickups"][0]["items"][0]
    assert (item["length"], item["width"], item["height"], item["weight"]) == (102, 77, 11, 6)
    assert item["value"] == {"amount": 3000_00, "currency_code": "USD"} and item["type"] == "fine_art.painting"
    assert sent["pickups"][0]["contacts"][0]["phone"] == "+17185550100"
    assert sent["delivery"]["type"] == "white_glove" and sent["shipping_speed"] == "express"
    assert sent["delivery"]["address"]["country_code"] == "US" and sent["contract_insurance"] is True


def test_a_piece_missing_its_packed_size_or_pickup_address_says_so(db, client, auth_headers, convelio):
    artist = make_user(db, seller=True)
    piece = make_piece(db, artist, price_cents=500_00, status="live")
    buyer, address = _buyer(db)

    response = _quote(client, auth_headers(buyer), piece, address)

    assert response.status_code == 409
    assert "packed length" in response.get_json()["message"]
    assert convelio.quotes == []


def test_checkout_pays_the_stored_quote_and_books_the_courier_once_paid(db, client, auth_headers, convelio):
    artist, piece = _shippable(db)
    buyer, address = _buyer(db)
    quote = _quote(client, auth_headers(buyer), piece, address).get_json()["data"]

    placed = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                         json={"addressId": str(address.id), "quoteId": quote["id"]})
    assert placed.status_code == 201, placed.get_json()
    order = placed.get_json()["data"]
    assert order["shippingCents"] == 365_00 and order["insuranceCents"] == 25_00
    assert order["totalCents"] == 3000_00 + 365_00 + order["taxCents"]
    assert convelio.orders == [], "nothing is booked before payment (D-5)"

    paid = client.post(f"/api/orders/{order['id']}/confirm", headers=auth_headers(buyer))
    assert paid.status_code == 200, paid.get_json()
    assert len(convelio.orders) == 1
    shipment = db.execute(select(Shipment)).scalar_one()
    assert shipment.booking_state == "booked" and shipment.provider_order_id == "o_1"
    assert shipment.actual_shipping_cost_cents == 365_00
    assert_ledger_balanced(db)


def test_without_a_quote_checkout_is_refused_while_convelio_is_on(db, client, auth_headers, convelio):
    _, piece = _shippable(db)
    buyer, address = _buyer(db)
    response = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                           json={"addressId": str(address.id), "shippingMethod": "standard"})
    assert response.status_code == 400 and "quote" in response.get_json()["message"]


def test_a_custom_quote_waits_for_convelio_then_the_buyer_is_told(db, client, auth_headers, convelio):
    _, piece = _shippable(db)
    buyer, address = _buyer(db)
    convelio.mode = "processing"
    quote = _quote(client, auth_headers(buyer), piece, address).get_json()["data"]
    assert quote["pending"] is True and quote["shippingCents"] is None

    early = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "quoteId": quote["id"]})
    assert early.status_code == 409 and "still being priced" in early.get_json()["message"]

    provider_id = db.get(ShippingQuote, uuid.UUID(quote["id"])).provider_quote_id
    assert signed_webhook(client, {"event": "custom_quote_ready", "created": "now",
                            "payload": {"quote_id": provider_id}}).status_code == 200

    ready = client.get(f"/api/shipping-quotes/{quote['id']}", headers=auth_headers(buyer)).get_json()["data"]
    assert ready["status"] == "ready" and ready["totalShippingCents"] == 365_00
    assert len(_notes(db, buyer, "shipping_quote_ready")) == 1


# --- webhooks ------------------------------------------------------------------------------------

def test_webhooks_need_a_valid_signature_and_duplicates_are_ignored(db, client, convelio):
    raw = json.dumps({"event": "quote_paid", "payload": {}}).encode()
    bad = client.post("/api/webhooks/convelio", data=raw, content_type="application/json",
                      headers={"X-Convelio-signature": "0" * 64})
    assert bad.status_code == 401
    event = {"event": "quote_paid", "created": "x", "payload": {"quote_id": "q"}}
    assert signed_webhook(client, event).status_code == 200
    again = signed_webhook(client, event)
    assert again.status_code == 200 and again.get_json()["duplicate"] is True
    assert db.query(ProviderWebhookEvent).count() == 1


def _booked_order(db, client, auth_headers, convelio):
    artist, piece = _shippable(db)
    buyer, address = _buyer(db)
    quote = _quote(client, auth_headers(buyer), piece, address).get_json()["data"]
    order = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "quoteId": quote["id"]}).get_json()["data"]
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth_headers(buyer))
    return artist, piece, buyer, uuid.UUID(order["id"])


def test_convelio_statuses_move_the_order_and_tell_the_buyer(db, client, auth_headers, convelio):
    artist, piece, buyer, order_id = _booked_order(db, client, auth_headers, convelio)

    for status in ("shipment_created", "picked_up", "out_for_delivery", "shipment_completed"):
        assert signed_webhook(client, {"event": "shipment_status_changed", "created": status,
                                "payload": {"order_id": "o_1", "status": status}}).status_code == 200

    db.expire_all()
    order = db.get(Order, order_id)
    assert order.status == "awaiting_confirmation"
    shipment = db.execute(select(Shipment)).scalar_one()
    assert shipment.status == "delivered" and shipment.delivered_at is not None
    assert {n.type for n in db.query(Notification).filter_by(user_id=buyer.id)} >= {
        "shipment_picked_up", "shipment_out_for_delivery", "order_delivered"}
    seen = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).get_json()["data"]
    card = seen["viewerOrder"]
    assert card["side"] == "buyer" and card["shipment"]["trackingUrl"] == "https://track.convelio.test/x"
    assert all(step["done"] for step in card["shipment"]["steps"])
    assert client.get(f"/api/pieces/{piece.id}", headers=auth_headers(make_user(db))).get_json()["data"]["viewerOrder"] is None


def test_a_delivered_order_completes_itself_after_7_days_and_pays_the_artist(db, client, auth_headers, convelio):
    artist, piece, buyer, order_id = _booked_order(db, client, auth_headers, convelio)
    signed_webhook(client, {"event": "shipment_status_changed", "created": "x",
                     "payload": {"order_id": "o_1", "status": "shipment_completed"}})

    assert shipping_jobs.auto_complete_delivered() == 0, "not before the 7 days"
    db.execute(update(Shipment).values(delivered_at=datetime.now(timezone.utc) - timedelta(days=8)))
    db.commit()
    assert shipping_jobs.auto_complete_delivered() == 1
    db.expire_all()
    assert db.get(Order, order_id).status == "completed"
    assert_ledger_balanced(db)


def test_a_booking_that_times_out_is_never_retried_blind(db, client, auth_headers, convelio):
    convelio.order_mode = "timeout"
    artist, piece, buyer, order_id = _booked_order(db, client, auth_headers, convelio)
    shipment = db.execute(select(Shipment)).scalar_one()
    assert shipment.booking_state == "unknown"

    assert booking_service.book_order(str(order_id)) == {"state": "unknown"}, "no second booking"
    quote = db.execute(select(ShippingQuote)).scalar_one()
    signed_webhook(client, {"event": "order_created", "created": "x",
                     "payload": {"quote_id": quote.provider_quote_id, "order_id": "o_late"}})
    db.expire_all()
    shipment = db.execute(select(Shipment)).scalar_one()
    assert shipment.booking_state == "booked" and shipment.provider_order_id == "o_late"


def test_a_refused_booking_can_be_booked_again_by_ops(db, client, auth_headers, convelio):
    convelio.order_mode = "refuse"
    artist, piece, buyer, order_id = _booked_order(db, client, auth_headers, convelio)
    assert db.execute(select(Shipment.booking_state)).scalar() == "failed"

    convelio.order_mode = "ok"
    assert booking_service.book_order(str(order_id), retry=True)["state"] == "booked"


# --- estimate, pickup address, event pickup ----------------------------------------------------

def _estimate(client, piece, query="?zip=90049"):
    return client.get(f"/api/pieces/{piece.id}/shipping-estimate{query}").get_json()["data"]


def test_the_piece_page_estimate_is_convelios_price_saved_for_a_day(db, client, convelio, flush_redis):
    """Convelio, 21 Nov: estimates work on US routes. Piece views must not spend the monthly
    call limit, so one answer serves a piece and ZIP until something it depends on changes."""
    convelio.estimate_mode = "ok"
    _, piece = _shippable(db)

    first = _estimate(client, piece)
    again = _estimate(client, piece)

    assert first == again
    assert first["source"] == "convelio" and first["lowCents"] == first["highCents"] == 300_00
    assert convelio.estimates == 1, "the second view is answered from the cache"
    _estimate(client, piece, "?zip=10001")
    assert convelio.estimates == 2, "another ZIP is another route"
    piece.weight_kg = 9
    db.commit()
    _estimate(client, piece)
    assert convelio.estimates == 3, "a changed piece is priced again"


def test_no_automatic_estimate_is_quote_on_request_not_a_guess(db, client, convelio, flush_redis):
    _, piece = _shippable(db)  # the fake answers 422, as Convelio does for routes it can't price

    data = _estimate(client, piece)
    _estimate(client, piece)

    assert data["available"] is True and data["source"] == "on_request"
    assert data["lowCents"] is None and data["highCents"] is None
    assert data["message"] == "Shipping is quoted at checkout."
    assert convelio.estimates == 1, "a 422 is an answer too, and saved like one"


def test_over_convelios_monthly_limit_the_piece_page_says_quote_on_request(db, client, convelio,
                                                                          flush_redis):
    convelio.estimate_mode = "429"
    _, piece = _shippable(db)

    assert _estimate(client, piece)["source"] == "on_request"


def test_a_large_glazed_piece_is_quoted_by_hand_without_asking_convelio(db, client, convelio, flush_redis):
    convelio.estimate_mode = "ok"
    _, big = _shippable(db)  # packed 102 x 77 cm
    big.shipping_materials = ["framed_glass"]
    _, small = _shippable(db)
    small.package_length_cm, small.package_width_cm = 60, 50
    small.shipping_materials = ["framed_glass"]
    db.commit()

    assert _estimate(client, big)["source"] == "on_request"
    assert convelio.estimates == 0
    assert client.get(f"/api/pieces/{big.id}").get_json()["data"]["shippingQuotedByHand"] is True
    assert client.get(f"/api/pieces/{small.id}").get_json()["data"]["shippingQuotedByHand"] is False
    assert _estimate(client, small)["source"] == "convelio", "smaller glazed work is priced instantly"


def test_the_estimate_still_works_when_redis_is_down(db, client, convelio, monkeypatch):
    from src.shared.config import redis_client

    def down():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(redis_client, "get_redis_client", down)
    convelio.estimate_mode = "ok"
    _, piece = _shippable(db)

    assert _estimate(client, piece)["source"] == "convelio"


def test_the_size_table_is_only_for_when_convelio_is_off(db, client, monkeypatch):
    monkeypatch.setenv("CONVELIO_ENABLED", "false")
    _, piece = _shippable(db)

    data = _estimate(client, piece)

    assert data["source"] == "table" and data["lowCents"] < data["highCents"]
    assert data["lowCents"] >= 700_00, "set from Convelio's real prices, not the old guesses"
    bare = make_piece(db, make_user(db, seller=True), price_cents=100_00, status="live")
    assert _estimate(client, bare)["available"] is False


def test_a_convelio_429_is_the_monthly_limit_not_an_outage():
    import httpx

    from src.modules.shipping import convelio_client

    error = convelio_client._problem(
        httpx.Response(429, request=httpx.Request("POST", "https://api.convelio.test/v2/quote")))

    assert (error.status_code, error.upstream) == (503, 429)
    assert error.message == "The shipping service is busy right now. Please try again shortly."


def test_webhooks_check_a_separate_signing_secret_when_one_is_set(db, client, convelio, monkeypatch):
    import hashlib
    import hmac

    monkeypatch.setenv("CONVELIO_WEBHOOK_SECRET", "live_signing_token")
    event = {"event": "quote_paid", "created": "y", "payload": {"quote_id": "q2"}}

    assert signed_webhook(client, event).status_code == 401, "the API key no longer signs"
    raw = json.dumps(event).encode()
    sig = hmac.new(b"live_signing_token", raw, hashlib.sha256).hexdigest()
    ok = client.post("/api/webhooks/convelio", data=raw, content_type="application/json",
                     headers={"X-Convelio-signature": sig})
    assert ok.status_code == 200


def test_a_quote_can_be_bought_on_for_7_days_by_default(db, client, auth_headers, convelio, monkeypatch):
    """D1 (11 Dec): 168 hours. Convelio's own production quotes hold for 30 days."""
    monkeypatch.delenv("SHIPPING_QUOTE_VALID_HOURS", raising=False)
    _, piece = _shippable(db)
    buyer, address = _buyer(db)

    quote = _quote(client, auth_headers(buyer), piece, address).get_json()["data"]

    left = datetime.fromisoformat(quote["expiresAt"]) - datetime.now(timezone.utc)
    assert timedelta(hours=167, minutes=55) < left <= timedelta(hours=168)


def test_the_pickup_address_is_the_artists_own_us_address_with_a_phone(db, client, auth_headers):
    artist = make_user(db, seller=True)
    abroad = make_address(db, artist, country="FR")
    no_phone = make_address(db, artist, phone="")
    good = make_address(db, artist, phone="212-555-0199")
    someone_elses = make_address(db, make_user(db))
    db.commit()
    auth = auth_headers(artist)

    assert client.put("/api/user/me/pickup-address", json={"addressId": str(abroad.id)}, headers=auth).status_code == 400
    assert client.put("/api/user/me/pickup-address", json={"addressId": str(no_phone.id)}, headers=auth).status_code == 400
    assert client.put("/api/user/me/pickup-address", json={"addressId": str(someone_elses.id)}, headers=auth).status_code == 404
    saved = client.put("/api/user/me/pickup-address", json={"addressId": str(good.id)}, headers=auth)
    assert saved.status_code == 200 and saved.get_json()["data"]["pickupAddress"]["id"] == str(good.id)
    piece = make_piece(db, artist, price_cents=100_00, status="live")
    ready = client.get(f"/api/pieces/{piece.id}", headers=auth).get_json()["data"]["shippingReady"]
    assert ready["ready"] is False and "weight" in ready["missing"]


def test_flat_rates_still_work_while_convelio_is_off(db, client, auth_headers):
    artist = make_user(db, seller=True)
    piece = make_piece(db, artist, price_cents=200_00, status="live")
    buyer, address = _buyer(db)
    quote = client.get(f"/api/pieces/{piece.id}/shipping-quote").get_json()["data"]
    assert quote["live"] is False and {m["id"] for m in quote["methods"]} >= {"standard", "express"}
    placed = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                         json={"addressId": str(address.id), "shippingMethod": "standard"})
    assert placed.status_code == 201 and placed.get_json()["data"]["shippingCents"] == 500


def test_stripe_tax_prices_the_artwork_and_the_shipping_by_address(db, client, auth_headers, convelio,
                                                                stripe_enabled, monkeypatch):
    class _Calc:
        calls = []

        @staticmethod
        def create(**kwargs):
            _Calc.calls.append(kwargs)
            return {"id": "taxcalc_1", "tax_amount_exclusive": 301_23}

    stripe_enabled.tax = type("T", (), {"Calculation": _Calc})
    monkeypatch.setattr("src.shared.config.stripe_client.get_stripe", lambda: stripe_enabled)
    monkeypatch.setattr("src.shared.config.stripe_client.stripe_configured", lambda: True)
    monkeypatch.setenv("SALES_TAX_PROVIDER", "stripe")
    _, piece = _shippable(db)
    buyer, address = _buyer(db)
    quote = _quote(client, auth_headers(buyer), piece, address).get_json()["data"]

    order = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "quoteId": quote["id"]}).get_json()["data"]

    assert order["taxCents"] == 301_23
    call = _Calc.calls[0]
    assert call["shipping_cost"] == {"amount": 365_00}
    assert call["customer_details"]["address"]["state"] == "CA"
    assert db.get(Order, uuid.UUID(order["id"])).tax_calculation_id == "taxcalc_1"


# --- listing: Convelio needs the packed size, weight and a pickup address ----------------------

def _media(client, headers):
    response = client.post("/api/media/presign", json={"purpose": "piece", "contentType": "image/jpeg"},
                           headers=headers)
    return response.get_json()["data"]["url"]


def _sale_body(client, headers, **extra):
    return {"mediaUrl": _media(client, headers), "title": "Tide", "isForSale": True, "listingType": "fixed",
            "priceCents": 900_00, "medium": "Oil on canvas", "dimensions": {"width": 40, "height": 60, "unit": "cm"},
            **extra}


def test_listing_for_sale_needs_packed_size_weight_and_a_pickup_address(db, client, auth_headers, convelio):
    artist = make_user(db, seller=True)
    headers = auth_headers(artist)

    bare = client.post("/api/pieces", json=_sale_body(client, headers), headers=headers)
    assert bare.status_code == 400
    message = bare.get_json()["message"]
    assert "package weight" in message and "package length" in message and "pickup address" in message

    sized = dict(weightKg=4, packageLengthCm=70, packageWidthCm=55, packageHeightCm=6,
                 shippingItemType="fine_art.painting", shippingPacking="not_packed",
                 shippingMaterials=["framed_glass"])
    still = client.post("/api/pieces", json=_sale_body(client, headers, **sized), headers=headers)
    assert still.status_code == 400 and "pickup address" in still.get_json()["message"]

    studio = make_address(db, artist, phone="212-555-0199")
    client.put("/api/user/me/pickup-address", json={"addressId": str(studio.id)}, headers=headers)
    listed = client.post("/api/pieces", json=_sale_body(client, headers, **sized), headers=headers)
    assert listed.status_code == 201, listed.get_json()
    data = listed.get_json()["data"]
    assert (data["shippingItemType"], data["shippingPacking"], data["shippingMaterials"]) == (
        "fine_art.painting", "not_packed", ["framed_glass"])


def test_a_piece_not_for_sale_needs_none_of_it_and_bad_values_are_refused(db, client, auth_headers, convelio):
    artist = make_user(db, seller=True)
    headers = auth_headers(artist)
    shown = client.post("/api/pieces", json={"mediaUrl": _media(client, headers), "title": "Study"}, headers=headers)
    assert shown.status_code == 201

    bad = client.patch(f"/api/pieces/{shown.get_json()['data']['id']}", headers=headers,
                       json={"shippingItemType": "spaceship"})
    assert bad.status_code == 400

    turned_on = client.patch(f"/api/pieces/{shown.get_json()['data']['id']}", headers=headers,
                             json={"isForSale": True, "listingType": "fixed", "priceCents": 500_00,
                                   "medium": "Ink", "dimensions": {"width": 20, "height": 30, "unit": "cm"}})
    assert turned_on.status_code == 400 and "package weight" in turned_on.get_json()["message"]


def test_without_convelio_listing_works_as_before(db, client, auth_headers):
    artist = make_user(db, seller=True)
    headers = auth_headers(artist)
    listed = client.post("/api/pieces", json=_sale_body(client, headers), headers=headers)
    assert listed.status_code == 201, listed.get_json()
