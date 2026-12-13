"""Convelio follow-ups (2 Dec answers, 11 Dec decisions): the pure rules."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.modules.shipping import arrival, cancellation, damage_claims, shipping_config
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid


# --- D1: quote validity --------------------------------------------------------------------

def test_a_quote_holds_168_hours_by_default(monkeypatch):
    monkeypatch.delenv("SHIPPING_QUOTE_VALID_HOURS", raising=False)
    assert shipping_config.quote_valid_hours() == 168


def test_the_quote_window_is_still_a_setting(monkeypatch):
    monkeypatch.setenv("SHIPPING_QUOTE_VALID_HOURS", "24")
    assert shipping_config.quote_valid_hours() == 24


# --- transit -------------------------------------------------------------------------------

def test_transit_defaults_are_convelios(monkeypatch):
    monkeypatch.delenv("SHIPPING_TRANSIT_REGULAR", raising=False)
    monkeypatch.delenv("SHIPPING_TRANSIT_EXPRESS", raising=False)
    assert shipping_config.transit("regular_speed") == {
        "label": "15–25 business days", "minBusinessDays": 15, "maxBusinessDays": 25}
    assert shipping_config.transit("express") == {
        "label": "10–12 business days", "minBusinessDays": 10, "maxBusinessDays": 12}
    assert shipping_config.transit("teleport") is None


@pytest.mark.parametrize("raw, expected", [
    ("7 business days", ("7 business days", 7, 7)),
    ("12-8 days", ("12-8 days", 8, 12)),
    ("soon", ("15–25 business days", 15, 25)),  # no number: Convelio's figure
])
def test_transit_text_from_the_setting(monkeypatch, raw, expected):
    monkeypatch.setenv("SHIPPING_TRANSIT_REGULAR", raw)
    got = shipping_config.transit("regular_speed")
    assert (got["label"], got["minBusinessDays"], got["maxBusinessDays"]) == expected


# --- estimated arrival ---------------------------------------------------------------------

@pytest.mark.parametrize("start, days, expected", [
    (date(2026, 12, 7), 1, date(2026, 12, 8)),     # Mon + 1 = Tue
    (date(2026, 12, 11), 1, date(2026, 12, 14)),   # Fri + 1 = Mon (weekend skipped)
    (date(2026, 12, 12), 1, date(2026, 12, 14)),   # Sat + 1 = Mon
    (date(2026, 12, 4), 15, date(2026, 12, 25)),   # three working weeks
    (date(2026, 12, 4), 0, date(2026, 12, 4)),
])
def test_business_days_skip_weekends(start, days, expected):
    assert arrival.add_business_days(start, days) == expected


class _Db:
    def __init__(self, quote):
        self.quote = quote

    def get(self, _model, _key):
        return self.quote


def _shipment(**kw):
    base = dict(provider="convelio", booking_state="booked", provider_status=None,
                provider_cancel_state=None, delivered_at=None,
                shipment_date=datetime(2026, 12, 7, 9, tzinfo=timezone.utc), created_at=None,
                status="label_created", provider_order_ref="CVO-9", provider_order_id="o_9",
                provider_cancel_flagged_at=None, provider_cancelled_at=None,
                provider_cancel_fee_cents=None)
    base.update(kw)
    return SimpleNamespace(**base)


ORDER = SimpleNamespace(shipping_quote_id="q")


def test_express_booked_on_a_monday(monkeypatch):
    monkeypatch.delenv("SHIPPING_TRANSIT_EXPRESS", raising=False)
    window = arrival.arrival_window(_Db(SimpleNamespace(shipping_speed="express")), ORDER, _shipment())
    assert window["from"] == "2026-12-21" and window["to"] == "2026-12-23"
    assert window["estimate"] is True and window["speed"] == "express"


def test_no_window_without_a_booking_or_after_a_cancel():
    db = _Db(SimpleNamespace(shipping_speed="express"))
    assert arrival.arrival_window(db, ORDER, None) is None
    assert arrival.arrival_window(db, ORDER, _shipment(booking_state="failed")) is None
    assert arrival.arrival_window(db, ORDER, _shipment(booking_state="unknown")) is None
    assert arrival.arrival_window(db, ORDER, _shipment(provider_cancel_state="needed")) is None
    assert arrival.arrival_window(db, ORDER, _shipment(provider_status="canceled")) is None
    assert arrival.arrival_window(_Db(None), SimpleNamespace(shipping_quote_id=None), _shipment()) is None


def test_a_delivery_replaces_the_estimate():
    delivered = datetime(2026, 12, 20, 23, 30, tzinfo=timezone.utc)
    window = arrival.arrival_window(_Db(None), ORDER, _shipment(delivered_at=delivered))
    assert window == {"from": "2026-12-20", "to": "2026-12-20", "estimate": False}


# --- cancellation --------------------------------------------------------------------------

def test_free_until_is_48_hours_after_booking():
    shipment = _shipment()
    assert cancellation.free_until(shipment) == datetime(2026, 12, 9, 9, tzinfo=timezone.utc)
    view = cancellation.view(_shipment(provider_cancel_state="needed"))
    assert view["reference"] == "CVO-9" and view["email"] == "order@convelio.com"
    assert view["freeUntil"] == "2026-12-09T09:00:00+00:00"
    assert cancellation.view(_shipment()) is None


def test_the_ops_email_fails_open(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "ops@studio3.test")

    def boom():
        raise RuntimeError("database down")

    monkeypatch.setattr("src.shared.config.database.SessionLocal", boom)
    assert cancellation.email_ops("order", "shipment") is False


def test_a_negative_fee_is_refused():
    with pytest.raises(AppError) as exc:
        cancellation.mark_cancelled("o", "a", -1)
    assert exc.value.status_code == 400


# --- damage reports ------------------------------------------------------------------------

def test_hours_after_delivery_and_late():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    assert damage_claims.hours_after_delivery(None, now) is None
    assert damage_claims.hours_after_delivery(now - timedelta(hours=47, minutes=30), now) == Decimal("47.50")
    assert damage_claims.is_late(Decimal("48.00")) is False
    assert damage_claims.is_late(Decimal("48.01")) is True
    assert damage_claims.is_late(None) is None


def test_validate_defaults_to_other_with_no_photos(monkeypatch):
    assert damage_claims.validate({"reason": "x"}, "amara") == ("other", [])
    assert damage_claims.validate({"kind": "not_arrived", "photoUrls": None}, "amara") == ("not_arrived", [])


def test_next_steps_name_convelio_the_reference_and_the_receipt():
    line = damage_claims.next_steps("damaged", _shipment(), late=False)
    assert "order@convelio.com" in line and "CVO-9" in line and "sale receipt" in line
    assert "48 hours" not in line
    assert "48 hours" in damage_claims.next_steps("damaged", _shipment(), late=True)
    assert "courier" in damage_claims.next_steps("damaged", None, late=None)


# --- malformed ids -------------------------------------------------------------------------

def test_parse_uuid_raises_the_given_not_found():
    with pytest.raises(AppError) as exc:
        parse_uuid("feed", "Post not found.")
    assert (exc.value.status_code, exc.value.message) == (404, "Post not found.")
    with pytest.raises(AppError) as exc:
        parse_uuid(None, "Invalid event id.", 400)
    assert exc.value.status_code == 400
    value = parse_uuid("6f1c2f7e-0b8e-4a35-9b8f-1d2a3c4b5e6f", "x")
    assert parse_uuid(value, "x") is value
