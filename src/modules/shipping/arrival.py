"""The estimated arrival of a booked shipment (B32 `arrivalWindow`).

Convelio gives no ETA in its API, so the window is ours: the booking date plus the speed's
transit time in business days (Convelio, 2 Dec: Regular 15–25, Express 10–12; settings
SHIPPING_TRANSIT_*). Weekends are skipped; public holidays are not known and not skipped. It is
an estimate and says so (`estimate: true`). Once Convelio reports the delivery, the window is
that date (`estimate: false`).

Empty (None) when nothing is booked, or when the booking was cancelled.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from src.modules.shipping import shipping_config
from src.shared.models.shipment import Shipment
from src.shared.models.shipping import BOOKING_BOOKED, BOOKING_CANCELED, ShippingQuote


def add_business_days(start: date, days: int) -> date:
    """`days` working days (Mon–Fri) after `start`; a start on a weekend counts from Monday."""
    current = start
    remaining = max(0, int(days))
    while remaining:
        current += timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current


def _day(moment: datetime) -> date:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).date()


def arrival_window(db, order, shipment: Optional[Shipment]) -> Optional[dict]:
    if order is None or shipment is None:
        return None
    if shipment.provider_cancel_state or shipment.booking_state == BOOKING_CANCELED \
            or shipment.provider_status == "canceled":
        return None
    if shipment.delivered_at is not None:
        day = _day(shipment.delivered_at).isoformat()
        return {"from": day, "to": day, "estimate": False}
    if shipment.provider != "convelio" or shipment.booking_state != BOOKING_BOOKED:
        return None
    quote = db.get(ShippingQuote, order.shipping_quote_id) if order.shipping_quote_id else None
    transit = shipping_config.transit(quote.shipping_speed) if quote is not None else None
    booked_at = shipment.shipment_date or shipment.created_at
    if transit is None or booked_at is None:
        return None
    booked = _day(booked_at)
    return {
        "from": add_business_days(booked, transit["minBusinessDays"]).isoformat(),
        "to": add_business_days(booked, transit["maxBusinessDays"]).isoformat(),
        "estimate": True,
        "speed": quote.shipping_speed,
        "transit": transit["label"],
    }
