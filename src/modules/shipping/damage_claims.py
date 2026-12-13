"""Reporting a problem with a delivered artwork, and what ops does next (Convelio, 2 Dec; D3).

Convelio's insurance needs damage reported within 48 hours of delivery, with photos of the
damage and of the packaging inside and out, and the sale receipt as proof of value. So a
`damaged` report must carry photos, and every report records how many hours after delivery it
came. One past 48 hours is still accepted (D3) but flagged `late` for ops, whose claim may be
refused.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from src.modules.shipping import shipping_config
from src.shared.models.dispute import (
    DISPUTE_KIND_DAMAGED,
    DISPUTE_KIND_NOT_ARRIVED,
    DISPUTE_KIND_OTHER,
    DISPUTE_KINDS,
    MAX_DISPUTE_PHOTOS,
)
from src.shared.utils import messages
from src.shared.utils.app_error import AppError


def validate(body: dict, username: str) -> tuple[str, list[str]]:
    """`kind` and `photoUrls` from a report-an-issue body. Both optional: an old client sends
    only `reason`, which is kind `other` with no photos."""
    from src.shared.storage.s3_service import validate_user_media_url

    kind = body.get("kind")
    if kind in (None, ""):
        kind = DISPUTE_KIND_OTHER
    if kind not in DISPUTE_KINDS:
        raise AppError(messages.DISPUTE_KIND_INVALID, 400)
    photos = body.get("photoUrls")
    if photos is None:
        photos = []
    if not isinstance(photos, list) or not all(isinstance(u, str) and u.strip() for u in photos):
        raise AppError(messages.DISPUTE_PHOTOS_INVALID, 400)
    photos = [u.strip() for u in photos]
    if len(photos) > MAX_DISPUTE_PHOTOS:
        raise AppError(messages.DISPUTE_PHOTOS_TOO_MANY, 400)
    for url in photos:
        # Our own storage, under the reporter's own folder — as for posts, pieces and chat.
        validate_user_media_url(username, url)
    if kind == DISPUTE_KIND_DAMAGED and not photos:
        raise AppError(messages.DISPUTE_PHOTOS_REQUIRED, 400)
    return kind, photos


def hours_after_delivery(delivered_at: Optional[datetime],
                         now: Optional[datetime] = None) -> Optional[Decimal]:
    if delivered_at is None:
        return None
    if delivered_at.tzinfo is None:
        delivered_at = delivered_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    hours = Decimal(str(max(0.0, (now - delivered_at).total_seconds() / 3600)))
    return hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def is_late(hours) -> Optional[bool]:
    if hours is None:
        return None
    return float(hours) > shipping_config.DAMAGE_REPORT_HOURS


def _reference(shipment) -> Optional[str]:
    if shipment is None or shipment.provider != "convelio":
        return None
    return shipment.provider_order_ref or shipment.provider_order_id


def next_steps(kind: str, shipment, late: Optional[bool]) -> str:
    reference = _reference(shipment)
    email = shipping_config.CONVELIO_ORDERS_EMAIL
    if reference is None:
        return ("No Convelio shipment on record: take it up with the courier that carried it, "
                "using the buyer's photos and the sale receipt.")
    if kind == DISPUTE_KIND_NOT_ARRIVED:
        line = f"Ask Convelio where it is: email {email} quoting reference {reference}."
    elif kind == DISPUTE_KIND_DAMAGED:
        line = (f"Email {email} quoting reference {reference}, with the buyer's photos (damage, "
                f"and packaging inside and out) and the sale receipt as proof of value.")
    else:
        line = (f"Read the buyer's description. If it's about the shipment, email {email} quoting "
                f"reference {reference}, with the photos and the sale receipt.")
    if late:
        line += (" Reported more than 48 hours after delivery: Convelio may refuse the claim "
                 "(we accept it anyway).")
    return line


def view(dispute, shipment) -> Optional[dict]:
    """The report's details, for the admin console (API and pages)."""
    if dispute is None:
        return None
    hours = dispute.reported_hours_after_delivery
    late = is_late(hours)
    return {
        "kind": dispute.kind,
        "photoUrls": list(dispute.photo_urls or []),
        "hoursAfterDelivery": float(hours) if hours is not None else None,
        "withinWindow": None if late is None else not late,
        "late": late,
        "convelioReference": _reference(shipment),
        "nextSteps": next_steps(dispute.kind, shipment, late),
    }


def buyer_view(dispute) -> dict:
    """The additive fields the buyer's own order carries."""
    late = is_late(dispute.reported_hours_after_delivery)
    return {"kind": dispute.kind, "photoUrls": list(dispute.photo_urls or []), "late": late}
