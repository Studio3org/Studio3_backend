"""Convelio follow-ups of 2 Dec (decisions D1–D3 of 11 Dec), against the fake Convelio.

* D1: a quote holds 7 days (tests/api/test_shipping_phase8.py).
* Transit times per speed, on the options and on every quote.
* The estimated arrival once a shipment is booked.
* A paid order cancelled after booking: flagged for ops, ops emailed, and ops marks it cancelled
  with Convelio and records any fee (D2: the platform absorbs it).
* Damage reports: kind, photos, and late after 48 hours (D3: still accepted).
* The delivered notification asks for damage within 48 hours.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from src.modules.admin.admin_auth import SESSION_STARTED_KEY, SESSION_USER_KEY
from src.shared.models.audit import AuditEvent
from src.shared.models.dispute import Dispute
from src.shared.models.ledger import LedgerTransaction
from src.shared.models.notification import Notification
from src.shared.models.order import Order
from src.shared.models.shipment import Shipment
from src.shared.utils import messages
from tests.convelio_fixtures import signed_webhook
from tests.factories import make_address, make_order, make_piece, make_user
from tests.helpers import assert_ledger_balanced

pytestmark = pytest.mark.usefixtures("convelio")


def _shippable(db):
    artist = make_user(db, seller=True)
    studio = make_address(db, artist, city="Brooklyn", state="NY", zip="11201", phone="(718) 555-0100")
    artist.pickup_address_id = studio.id
    piece = make_piece(db, artist, price_cents=3000_00, status="live", package_length_cm=102,
                       package_width_cm=77, package_height_cm=11, weight_kg=5.4, title="Tide",
                       medium="Oil on canvas")
    db.commit()
    return artist, piece


def _booked_order(db, client, auth_headers, *, speed="regular_speed"):
    """Quote, checkout and (dev) payment: the courier is booked with Convelio."""
    artist, piece = _shippable(db)
    buyer = make_user(db)
    address = make_address(db, buyer, city="Los Angeles", state="CA", zip="90049")
    db.commit()
    quote = client.post(f"/api/pieces/{piece.id}/shipping-quotes", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "speed": speed}).get_json()["data"]
    order = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "quoteId": quote["id"]}).get_json()["data"]
    paid = client.post(f"/api/orders/{order['id']}/confirm", headers=auth_headers(buyer))
    assert paid.status_code == 200, paid.get_json()
    shipment = db.execute(select(Shipment)).scalar_one()
    assert shipment.booking_state == "booked"
    return artist, piece, buyer, uuid.UUID(order["id"])


def _shipment(db):
    db.expire_all()
    return db.execute(select(Shipment)).scalar_one()


# --- transit times -------------------------------------------------------------------------

def test_the_shipping_options_carry_the_transit_time_of_each_speed(db, client, auth_headers):
    _, piece = _shippable(db)
    options = client.get(f"/api/pieces/{piece.id}/shipping-quote",
                         headers=auth_headers(make_user(db))).get_json()["data"]

    assert options["speeds"] == ["regular_speed", "express"]  # unchanged
    assert options["transit"] == {
        "regular_speed": {"label": "15–25 business days", "minBusinessDays": 15, "maxBusinessDays": 25},
        "express": {"label": "10–12 business days", "minBusinessDays": 10, "maxBusinessDays": 12},
    }
    assert options["quoteValidHours"] == 168


def test_every_quote_carries_its_speeds_transit_time(db, client, auth_headers):
    _, piece = _shippable(db)
    buyer = make_user(db)
    address = make_address(db, buyer, city="Los Angeles", state="CA", zip="90049")
    db.commit()
    created = client.post(f"/api/pieces/{piece.id}/shipping-quotes", headers=auth_headers(buyer),
                          json={"addressId": str(address.id), "speed": "express"}).get_json()["data"]
    assert created["transit"] == {"label": "10–12 business days", "minBusinessDays": 10,
                                  "maxBusinessDays": 12}
    again = client.get(f"/api/shipping-quotes/{created['id']}",
                       headers=auth_headers(buyer)).get_json()["data"]
    assert again["transit"]["minBusinessDays"] == 10
    assert again["totalShippingCents"] == created["totalShippingCents"]  # existing fields unchanged


def test_the_transit_text_is_a_setting(db, client, auth_headers, monkeypatch):
    monkeypatch.setenv("SHIPPING_TRANSIT_REGULAR", "20-30 business days")
    _, piece = _shippable(db)
    options = client.get(f"/api/pieces/{piece.id}/shipping-quote",
                         headers=auth_headers(make_user(db))).get_json()["data"]
    assert options["transit"]["regular_speed"] == {"label": "20-30 business days",
                                                   "minBusinessDays": 20, "maxBusinessDays": 30}


# --- estimated arrival ---------------------------------------------------------------------

def test_a_booked_shipment_has_an_estimated_arrival_in_business_days(db, client, auth_headers):
    _, piece, buyer, _ = _booked_order(db, client, auth_headers)
    # Booked on a Friday: 15 business days later is three weeks on, a Friday; 25 is five weeks.
    friday = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
    db.execute(update(Shipment).values(shipment_date=friday))
    db.commit()

    card = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).get_json()["data"]["viewerOrder"]

    window = card["arrivalWindow"]
    assert window["estimate"] is True
    assert (window["from"], window["to"]) == ("2026-12-25", "2027-01-08")


def test_the_order_itself_carries_the_same_arrival_window(db, client, auth_headers):
    _, piece, buyer, order_id = _booked_order(db, client, auth_headers)
    card = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).get_json()["data"]["viewerOrder"]

    order = client.get(f"/api/orders/{order_id}", headers=auth_headers(buyer)).get_json()["data"]

    assert order["arrivalWindow"] is not None
    assert order["arrivalWindow"] == card["arrivalWindow"]


def test_once_delivered_the_window_is_the_delivery_date(db, client, auth_headers):
    _, piece, buyer, _ = _booked_order(db, client, auth_headers)
    signed_webhook(client, {"event": "shipment_status_changed", "created": "d",
                            "payload": {"order_id": "o_1", "status": "shipment_completed"}})
    delivered = _shipment(db).delivered_at.astimezone(timezone.utc).date().isoformat()

    card = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).get_json()["data"]["viewerOrder"]

    assert card["arrivalWindow"] == {"from": delivered, "to": delivered, "estimate": False}


def test_no_window_until_the_courier_is_booked(db, client, auth_headers, convelio):
    convelio.order_mode = "refuse"
    artist, piece = _shippable(db)
    buyer = make_user(db)
    address = make_address(db, buyer, city="Los Angeles", state="CA", zip="90049")
    db.commit()
    quote = client.post(f"/api/pieces/{piece.id}/shipping-quotes", headers=auth_headers(buyer),
                        json={"addressId": str(address.id)}).get_json()["data"]
    order = client.post(f"/api/pieces/{piece.id}/collect", headers=auth_headers(buyer),
                        json={"addressId": str(address.id), "quoteId": quote["id"]}).get_json()["data"]
    client.post(f"/api/orders/{order['id']}/confirm", headers=auth_headers(buyer))

    card = client.get(f"/api/pieces/{piece.id}", headers=auth_headers(buyer)).get_json()["data"]["viewerOrder"]
    assert card["arrivalWindow"] is None


# --- cancelled after booking ---------------------------------------------------------------

@pytest.fixture
def emails(monkeypatch):
    sent = []
    monkeypatch.setenv("ADMIN_EMAIL", "ops@studio3.test")
    monkeypatch.setattr("src.shared.notification.email_service.send_email",
                        lambda to, subject, html: sent.append((to, subject, html)) or True)
    return sent


def _artist_cancels(client, auth_headers, artist, order_id):
    return client.patch(f"/api/orders/{order_id}", headers=auth_headers(artist),
                        json={"status": "cancelled", "reason": "Damaged in the studio."})


def test_cancelling_after_booking_flags_the_booking_and_emails_ops(db, client, auth_headers, emails):
    artist, _, _, order_id = _booked_order(db, client, auth_headers)

    response = _artist_cancels(client, auth_headers, artist, order_id)

    assert response.status_code == 200, response.get_json()
    assert response.get_json()["data"]["status"] == "refunded"
    shipment = _shipment(db)
    assert shipment.provider_cancel_state == "needed"
    assert len(emails) == 1
    to, subject, html = emails[0]
    assert to == "ops@studio3.test"
    assert "CVO-1" in subject and "order@convelio.com" in html and str(order_id) in html
    free_until = (shipment.shipment_date + timedelta(hours=48)).strftime("%Y-%m-%d %H:%M")
    assert free_until in html


def test_it_shows_in_needs_attention_with_the_reference_and_free_until(db, client, auth_headers, emails):
    artist, _, _, order_id = _booked_order(db, client, auth_headers)
    _artist_cancels(client, auth_headers, artist, order_id)
    admin = make_user(db, is_admin=True)

    rows = client.get("/api/admin/disputes", headers=auth_headers(admin)).get_json()["data"]["shipments"]

    assert len(rows) == 1
    cancel = rows[0]["convelioCancellation"]
    assert cancel["state"] == "needed" and cancel["reference"] == "CVO-1"
    assert cancel["email"] == "order@convelio.com"
    booked = _shipment(db).shipment_date
    assert datetime.fromisoformat(cancel["freeUntil"]) == booked + timedelta(hours=48)

    with client.session_transaction() as session:
        session[SESSION_USER_KEY] = str(admin.id)
        session[SESSION_STARTED_KEY] = datetime.now(timezone.utc).timestamp()
    page = client.get("/admin/disputes").get_data(as_text=True)
    assert "to cancel with Convelio" in page and "CVO-1" in page and "Cancelled with Convelio" in page


def test_without_admin_email_the_cancel_still_goes_through(db, client, auth_headers, monkeypatch):
    monkeypatch.delenv("ADMIN_EMAIL", raising=False)
    artist, _, _, order_id = _booked_order(db, client, auth_headers)
    assert _artist_cancels(client, auth_headers, artist, order_id).status_code == 200
    assert _shipment(db).provider_cancel_state == "needed"


def test_an_order_never_booked_with_convelio_is_not_flagged(db, client, auth_headers, emails, stripe_enabled):
    seller, buyer = make_user(db, seller=True), make_user(db)
    piece = make_piece(db, seller, price_cents=300_00, status="sold")
    order = make_order(db, buyer=buyer, seller=seller, piece=piece, status="paid",
                       payment_reference="pi_order_1", stripe_charge_id="ch_order_1")
    from src.modules.payments import money
    money.book_order_paid(db, order, stripe_fee_cents=30)
    db.commit()

    assert _artist_cancels(client, auth_headers, seller, order.id).status_code == 200
    assert db.execute(select(Shipment)).scalar_one_or_none() is None
    assert emails == []


def _fee_transactions(db, order_id):
    return db.execute(select(LedgerTransaction).where(
        LedgerTransaction.idempotency_key == f"shipping_cost:{order_id}:convelio_cancel_fee"
    )).scalars().all()


def test_ops_marks_it_cancelled_with_convelio_and_the_fee_is_booked_once(db, client, auth_headers, emails):
    artist, _, _, order_id = _booked_order(db, client, auth_headers)
    _artist_cancels(client, auth_headers, artist, order_id)
    admin = make_user(db, is_admin=True)
    url = f"/api/admin/orders/{order_id}/convelio-cancelled"

    first = client.post(url, headers=auth_headers(admin), json={"fee": "100"})
    assert first.status_code == 200, first.get_json()
    data = first.get_json()["data"]
    assert data["result"] == {"status": "done", "feeCents": 100_00}
    assert data["convelioCancellation"]["state"] == "done"

    shipment = _shipment(db)
    assert shipment.provider_cancel_state == "done" and shipment.provider_cancel_fee_cents == 100_00
    assert shipment.provider_cancelled_by_admin_id == admin.id
    txns = _fee_transactions(db, order_id)
    assert len(txns) == 1 and txns[0].type == "shipping_cost_recorded"
    assert_ledger_balanced(db)

    again = client.post(url, headers=auth_headers(admin), json={"fee": "250"})
    assert again.status_code == 200
    assert again.get_json()["data"]["result"] == {"status": "already_done", "feeCents": 100_00}
    assert len(_fee_transactions(db, order_id)) == 1
    assert _shipment(db).provider_cancel_fee_cents == 100_00
    assert db.query(AuditEvent).filter_by(action="convelio_cancelled").count() == 1

    rows = client.get("/api/admin/disputes", headers=auth_headers(admin)).get_json()["data"]["shipments"]
    assert rows == [], "a finished cancellation leaves Needs attention"


def test_a_free_cancellation_books_no_fee(db, client, auth_headers, emails):
    artist, _, _, order_id = _booked_order(db, client, auth_headers)
    _artist_cancels(client, auth_headers, artist, order_id)
    admin = make_user(db, is_admin=True)

    response = client.post(f"/api/admin/orders/{order_id}/convelio-cancelled",
                           headers=auth_headers(admin), json={})

    assert response.get_json()["data"]["result"] == {"status": "done", "feeCents": 0}
    assert _fee_transactions(db, order_id) == []


def test_only_an_admin_can_mark_it_cancelled(db, client, auth_headers, emails):
    artist, _, buyer, order_id = _booked_order(db, client, auth_headers)
    _artist_cancels(client, auth_headers, artist, order_id)
    url = f"/api/admin/orders/{order_id}/convelio-cancelled"

    assert client.post(url, headers=auth_headers(artist), json={"fee": "100"}).status_code == 403
    assert client.post(url, headers=auth_headers(buyer), json={"fee": "100"}).status_code == 403
    assert client.post(url, json={"fee": "100"}).status_code == 401
    assert client.post(f"/admin/orders/{order_id}/convelio-cancelled", data={"fee": "100"}).status_code in (302, 401, 403)
    assert _shipment(db).provider_cancel_state == "needed"
    assert _fee_transactions(db, order_id) == []


def test_the_admin_page_button_marks_it_cancelled(db, client, auth_headers, emails):
    artist, _, _, order_id = _booked_order(db, client, auth_headers)
    _artist_cancels(client, auth_headers, artist, order_id)
    admin = make_user(db, is_admin=True)
    with client.session_transaction() as session:
        session[SESSION_USER_KEY] = str(admin.id)
        session[SESSION_STARTED_KEY] = datetime.now(timezone.utc).timestamp()

    response = client.post(f"/admin/orders/{order_id}/convelio-cancelled", data={"fee": "100.00"})

    assert response.status_code == 302
    assert _shipment(db).provider_cancel_state == "done"
    assert len(_fee_transactions(db, order_id)) == 1


def test_nothing_to_cancel_is_a_409(db, client, auth_headers):
    _, _, _, order_id = _booked_order(db, client, auth_headers)
    admin = make_user(db, is_admin=True)
    response = client.post(f"/api/admin/orders/{order_id}/convelio-cancelled",
                           headers=auth_headers(admin), json={"fee": "10"})
    assert response.status_code == 409


# --- damage reports ------------------------------------------------------------------------

def _photo(user, n=1):
    return f"http://localhost/api/media/local/{user.username.lower()}/disputes/{uuid.uuid4()}/original-{n}.jpg"


def _delivered(db, client, auth_headers, *, hours_ago=2):
    artist, piece, buyer, order_id = _booked_order(db, client, auth_headers)
    signed_webhook(client, {"event": "shipment_status_changed", "created": "d",
                            "payload": {"order_id": "o_1", "status": "shipment_completed"}})
    db.execute(update(Shipment).values(
        delivered_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago)))
    db.commit()
    return artist, buyer, order_id


def _report(client, auth_headers, buyer, order_id, **body):
    return client.post(f"/api/orders/{order_id}/report-issue", headers=auth_headers(buyer),
                       json={"reason": "The frame is cracked.", **body})


def test_an_old_client_sending_only_a_reason_still_works(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers)

    response = client.post(f"/api/orders/{order_id}/report-issue", headers=auth_headers(buyer),
                           json={"reason": "Not what I expected."})

    assert response.status_code == 200, response.get_json()
    dispute = response.get_json()["data"]["dispute"]
    assert dispute["kind"] == "other" and dispute["photoUrls"] == [] and dispute["late"] is False
    assert dispute["reason"] == "Not what I expected."


def test_damaged_needs_photos(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers)

    response = _report(client, auth_headers, buyer, order_id, kind="damaged")

    assert response.status_code == 400
    assert response.get_json()["message"] == messages.DISPUTE_PHOTOS_REQUIRED
    assert db.query(Dispute).count() == 0


@pytest.mark.parametrize("body, message", [
    ({"kind": "broken"}, messages.DISPUTE_KIND_INVALID),
    ({"photoUrls": "http://x"}, messages.DISPUTE_PHOTOS_INVALID),
    ({"photoUrls": [1]}, messages.DISPUTE_PHOTOS_INVALID),
    ({"photoUrls": ["https://evil.example/a.jpg"]}, "Media URL must belong to your account."),
])
def test_bad_kinds_and_photo_links_are_refused(db, client, auth_headers, body, message):
    _, buyer, order_id = _delivered(db, client, auth_headers)
    response = _report(client, auth_headers, buyer, order_id, **body)
    assert response.status_code == 400
    assert response.get_json()["message"] == message


def test_at_most_ten_photos(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers)
    eleven = [_photo(buyer, n) for n in range(11)]
    response = _report(client, auth_headers, buyer, order_id, kind="damaged", photoUrls=eleven)
    assert response.status_code == 400
    assert response.get_json()["message"] == messages.DISPUTE_PHOTOS_TOO_MANY


def test_someone_elses_photos_are_refused(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers)
    response = _report(client, auth_headers, buyer, order_id, kind="damaged",
                       photoUrls=[_photo(make_user(db))])
    assert response.status_code == 400


def test_a_damage_report_within_48_hours(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers, hours_ago=5)
    photos = [_photo(buyer, n) for n in range(3)]

    response = _report(client, auth_headers, buyer, order_id, kind="damaged", photoUrls=photos)

    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    assert data["status"] == "disputed"
    assert data["dispute"]["kind"] == "damaged" and data["dispute"]["photoUrls"] == photos
    assert data["dispute"]["late"] is False
    dispute = db.query(Dispute).one()
    assert 4.9 < float(dispute.reported_hours_after_delivery) < 5.1


def test_a_damage_report_after_48_hours_is_accepted_but_late(db, client, auth_headers):
    _, buyer, order_id = _delivered(db, client, auth_headers, hours_ago=72)
    admin = make_user(db, is_admin=True)

    response = _report(client, auth_headers, buyer, order_id, kind="damaged",
                       photoUrls=[_photo(buyer)])

    assert response.status_code == 200
    assert response.get_json()["data"]["dispute"]["late"] is True

    rows = client.get("/api/admin/disputes", headers=auth_headers(admin)).get_json()["data"]["disputes"]
    claim = rows[0]["claim"]
    assert claim["kind"] == "damaged" and claim["late"] is True and claim["withinWindow"] is False
    assert 71.9 < claim["hoursAfterDelivery"] < 72.1
    assert claim["convelioReference"] == "CVO-1"
    assert "order@convelio.com" in claim["nextSteps"] and "sale receipt" in claim["nextSteps"]
    assert "CVO-1" in claim["nextSteps"] and "48 hours" in claim["nextSteps"]

    detail = client.get(f"/api/admin/orders/{order_id}", headers=auth_headers(admin)).get_json()["data"]
    assert detail["claim"]["photoUrls"] == claim["photoUrls"]

    with client.session_transaction() as session:
        session[SESSION_USER_KEY] = str(admin.id)
        session[SESSION_STARTED_KEY] = datetime.now(timezone.utc).timestamp()
    page = client.get(f"/admin/orders/{order_id}").get_data(as_text=True)
    assert "late" in page and "CVO-1" in page and "order@convelio.com" in page
    assert client.get("/admin/disputes").status_code == 200


# --- the delivered notification ------------------------------------------------------------

def test_the_delivered_notification_asks_for_damage_within_48_hours(db, client, auth_headers):
    _, _, buyer, _ = _booked_order(db, client, auth_headers)
    signed_webhook(client, {"event": "shipment_status_changed", "created": "d",
                            "payload": {"order_id": "o_1", "status": "shipment_completed"}})
    note = db.execute(select(Notification).where(Notification.user_id == buyer.id,
                                                 Notification.type == "order_delivered")).scalar_one()
    assert note.payload["message"] == messages.ORDER_DELIVERED_BODY
    assert "If anything is damaged, report it within 48 hours with photos." in note.payload["message"]


def test_a_hand_entered_delivery_says_the_same(db, client, auth_headers):
    seller, buyer = make_user(db, seller=True), make_user(db)
    piece = make_piece(db, seller, price_cents=300_00, status="sold")
    order = make_order(db, buyer=buyer, seller=seller, piece=piece, status="paid")
    db.commit()
    admin = make_user(db, is_admin=True)
    assert client.post(f"/api/orders/{order.id}/shipment", headers=auth_headers(admin),
                       json={"courier": "FedEx", "trackingNumber": "1Z"}).status_code == 201
    assert client.patch(f"/api/orders/{order.id}/shipment", headers=auth_headers(admin),
                        json={"status": "delivered"}).status_code == 200
    db.expire_all()
    assert db.get(Order, order.id).status == "awaiting_confirmation"
    note = db.execute(select(Notification).where(Notification.user_id == buyer.id,
                                                 Notification.type == "order_delivered")).scalar_one()
    assert note.payload["message"] == messages.ORDER_DELIVERED_BODY
