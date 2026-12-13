"""Shipping settings (Phase 8). Everything still waiting on an answer from Convelio or the
client is a setting here, so the answer changes a value, not the code.

* CONVELIO_ENABLED — on by default: every shipment goes through Convelio whenever a key is
  set (CONVELIO_API_KEY). `false` switches back to the flat rates — the fallback for an
  environment without Convelio.
* CONVELIO_API_KEY / CONVELIO_BASE_URL — `sk_test_` keys go to the sandbox unless the URL is
  set.
* CONVELIO_WEBHOOK_SECRET — what Convelio signs webhooks with, when that isn't the API key.
  Empty = the API key. Convelio confirmed on 2 Dec that production is signed with the sk_live_
  key itself, so this stays empty everywhere; it remains only as an escape hatch.
* SHIPPING_QUOTE_VALID_HOURS — how long a quote can be bought on. 168 hours (7 days) by
  default (D1, 11 Dec). Convelio said on 2 Dec that production quotes hold for 30 days; we
  keep a shorter window of our own so a buyer never pays on a price that is weeks old.
* SHIPPING_TRANSIT_REGULAR / SHIPPING_TRANSIT_EXPRESS — the transit time shown for each speed,
  as text ("15–25 business days"); the first and last numbers in it are the business-day range
  used for the estimated arrival. Convelio's figures of 2 Dec: Regular 15–25, Express 10–12.
* ORDER_AUTO_COMPLETE_DAYS — D-9: days after delivery before an unconfirmed order completes
  and the artist is paid.
* SHIPPING_INSURANCE_DEFAULT — D-4: insurance pre-ticked.

Convelio's answers of 2 Dec, and what we decided (11 Dec):

* **Cancelling a booked shipment** is by email only, to order@convelio.com (no API). Free within
  48 hours of booking if nothing has moved; after that a €100 minimum fee; once a label or
  pickup is booked, its full cost. D2: the platform absorbs the fee for now — no warning to the
  artist and no automatic charge. A paid order cancelled after booking is flagged for ops
  (`shipping.cancellation`), who email Convelio and record any fee from the admin console.
* **Insurance claims** need the damage reported within 48 hours of delivery, with photos of the
  damage and of the packaging inside and out, and the sale receipt as proof of value. D3: a
  report after 48 hours is still accepted, but flagged late for ops.
* **Webhooks in production** are signed with the sk_live_ key itself (no separate secret), so
  CONVELIO_WEBHOOK_SECRET stays empty there.
"""
import os
import re

SANDBOX_URL = "https://api.sandbox.convelio.com/v2"
PRODUCTION_URL = "https://api.convelio.com/v2"


def _flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def api_key() -> str:
    return (os.getenv("CONVELIO_API_KEY") or "").strip()


def webhook_secret() -> str:
    return (os.getenv("CONVELIO_WEBHOOK_SECRET") or "").strip() or api_key()


def enabled() -> bool:
    return _flag("CONVELIO_ENABLED", True) and bool(api_key())


def base_url() -> str:
    explicit = (os.getenv("CONVELIO_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    return SANDBOX_URL if api_key().startswith("sk_test_") else PRODUCTION_URL


def quote_valid_hours() -> float:
    return max(1.0, _number("SHIPPING_QUOTE_VALID_HOURS", 168))


# Convelio's transit times (2 Dec), per speed: the text shown, and the business-day range in it.
TRANSIT_DEFAULTS = {
    "regular_speed": ("SHIPPING_TRANSIT_REGULAR", "15–25 business days"),
    "express": ("SHIPPING_TRANSIT_EXPRESS", "10–12 business days"),
}


def _parse_transit(label: str):
    numbers = [int(n) for n in re.findall(r"\d+", label or "")]
    if not numbers:
        return None
    low, high = numbers[0], numbers[-1] if len(numbers) > 1 else numbers[0]
    return min(low, high), max(low, high)


def transit(speed: str) -> dict | None:
    """`{"label", "minBusinessDays", "maxBusinessDays"}` for a speed, or None for one we don't
    know. A setting with no number in it falls back to Convelio's figure."""
    if speed not in TRANSIT_DEFAULTS:
        return None
    name, default = TRANSIT_DEFAULTS[speed]
    label = (os.getenv(name) or "").strip() or default
    days = _parse_transit(label)
    if days is None:
        label, days = default, _parse_transit(default)
    return {"label": label, "minBusinessDays": days[0], "maxBusinessDays": days[1]}


def transit_by_speed() -> dict:
    return {speed: transit(speed) for speed in TRANSIT_DEFAULTS}


# Convelio's terms (2 Dec): cancellation by email, free for 48 hours after booking.
CONVELIO_ORDERS_EMAIL = "order@convelio.com"
FREE_CANCEL_HOURS = 48
# Damage must be reported to Convelio within this many hours of delivery.
DAMAGE_REPORT_HOURS = 48


def admin_email() -> str:
    """Where ops alerts go: the admin account's address (also used by bootstrap_admin)."""
    return (os.getenv("ADMIN_EMAIL") or "").strip()


def auto_complete_days() -> float:
    return max(0.0, _number("ORDER_AUTO_COMPLETE_DAYS", 7))


def insurance_default() -> bool:
    return _flag("SHIPPING_INSURANCE_DEFAULT", True)


# Days without a Convelio update before a booked shipment is flagged for ops.
STALE_SHIPMENT_DAYS = 10
