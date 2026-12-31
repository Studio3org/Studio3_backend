"""B60: the Apple Pay sheet's totals from the city, state and ZIP it hands over before payment.

Runs without a database (`pytest tests/unit/test_checkout_estimate_b60.py --noconftest`): the
piece, the estimate and the tax are stood in for; the request is a Flask request context.
"""
import types
import uuid

import pytest
from flask import Flask, g

from src.modules.shipping import shipping_controller
from src.shared.utils.app_error import AppError


def _flat_tax(shipping_cents):
    return 289  # 8.25% of $35.00, whatever the shipping


def test_a_convelio_estimate_is_exact_and_adds_up():
    body = shipping_controller.checkout_estimate_body(
        {"available": True, "source": "convelio", "lowCents": 18000, "highCents": 18000},
        artwork_cents=3500, insurance=True, tax_for=_flat_tax)
    assert body["shippingCents"] == 18000
    assert body["shippingExact"] is True
    assert body["insurance"] is True
    assert body["insuranceCents"] is None
    assert body["taxCents"] == 289
    assert body["totalCents"] == 3500 + 18000 + 289


def test_a_range_uses_the_top_and_is_not_exact():
    body = shipping_controller.checkout_estimate_body(
        {"available": True, "source": "table", "lowCents": 12000, "highCents": 22000},
        artwork_cents=3500, insurance=False, tax_for=_flat_tax)
    assert body["shippingCents"] == 22000
    assert body["shippingExact"] is False


def test_on_request_leaves_shipping_open_with_its_message():
    seen = []

    def tax(shipping_cents):
        seen.append(shipping_cents)
        return 289

    body = shipping_controller.checkout_estimate_body(
        {"available": True, "source": "on_request", "lowCents": None, "highCents": None,
         "message": "Shipping is quoted at checkout."},
        artwork_cents=3500, insurance=True, tax_for=tax)
    assert body["shippingCents"] is None
    assert body["shippingExact"] is False
    assert body["message"] == "Shipping is quoted at checkout."
    assert seen == [0]
    assert body["totalCents"] == 3500 + 289


def test_no_estimate_says_why():
    body = shipping_controller.checkout_estimate_body(
        {"available": False, "reason": "The artist hasn't added a pickup address yet.",
         "missing": ["pickup address"]},
        artwork_cents=3500, insurance=True, tax_for=_flat_tax)
    assert body["shippingCents"] is None
    assert body["message"] == "The artist hasn't added a pickup address yet."


class _Db:
    def __init__(self, me):
        self.me = me

    def get(self, model, key):
        return self.me

    def close(self):
        pass


def _call(monkeypatch, query, *, piece_owner=None, for_sale=True):
    me = types.SimpleNamespace(id=uuid.uuid4())
    piece = types.SimpleNamespace(id=uuid.uuid4(), user_id=piece_owner or uuid.uuid4(),
                                  price_cents=3500)
    monkeypatch.setattr(shipping_controller, "SessionLocal", lambda: _Db(me))
    monkeypatch.setattr(shipping_controller, "get_piece", lambda db, pid: piece)
    from src.modules.pieces import listing_rules

    def purchasable(p):
        if not for_sale:
            raise AppError("This piece is no longer available.", 409)

    monkeypatch.setattr(listing_rules, "assert_purchasable_fixed", purchasable)
    asked = {}

    def estimate(db, p, postcode, state):
        asked.update(postcode=postcode, state=state)
        return {"available": True, "source": "convelio", "lowCents": 18000, "highCents": 18000}

    monkeypatch.setattr(shipping_controller.quote_service, "estimate", estimate)
    monkeypatch.setattr(shipping_controller.shipping_config, "enabled", lambda: True)
    monkeypatch.setattr(shipping_controller.shipping_config, "insurance_default", lambda: True)
    from src.shared.config import tax_service

    taxed = {}

    def compute(*, artwork_cents, shipping_cents, address, reference):
        taxed.update(address=address, shipping_cents=shipping_cents)
        return 289, None

    monkeypatch.setattr(tax_service, "compute", compute)
    app = Flask(__name__)
    with app.test_request_context(f"/api/pieces/{piece.id}/checkout-estimate", query_string=query):
        g.user = {"id": str(me.id) if piece_owner is None else str(piece_owner)}
        if piece_owner is not None:
            me.id = piece_owner
        body, status = shipping_controller.checkout_estimate(str(piece.id))
    return body, status, asked, taxed


def test_the_endpoint_estimates_for_the_sheet_address(monkeypatch):
    body, status, asked, taxed = _call(monkeypatch, {"zip": "75225", "state": "tx", "city": "Dallas"})
    assert status == 200
    assert asked == {"postcode": "75225", "state": "TX"}
    assert taxed["address"]["city"] == "Dallas"
    assert taxed["address"]["zip"] == "75225"
    assert taxed["shipping_cents"] == 18000
    assert body["totalCents"] == 3500 + 18000 + 289
    assert body["live"] is True


def test_outside_the_us_is_refused(monkeypatch):
    with pytest.raises(AppError) as err:
        _call(monkeypatch, {"zip": "SW1A", "country": "GB"})
    assert err.value.status_code == 400
    assert "US only" in err.value.message


def test_your_own_piece_is_refused(monkeypatch):
    with pytest.raises(AppError) as err:
        _call(monkeypatch, {"zip": "75225"}, piece_owner=uuid.uuid4())
    assert err.value.status_code == 400


def test_a_piece_no_longer_for_sale_is_refused(monkeypatch):
    with pytest.raises(AppError) as err:
        _call(monkeypatch, {"zip": "75225"}, for_sale=False)
    assert err.value.status_code == 409
