"""Pieces controller."""
import uuid
from typing import Optional

from flask import request, g
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.models.piece import Piece
from src.shared.models.user import User
from src.shared.storage.s3_service import validate_user_media_url
from src.shared.moderation.text_filter import ensure_clean_fields
from src.shared.utils.app_error import AppError
from src.shared.utils.ids import parse_uuid
from src.modules.user import drafts
from src.modules.auth.auth_dao import find_user_by_username
from src.modules.user.user_dao import get_user_by_id
from src.modules.pieces.pieces_dao import (
    batch_list_piece_media,
    create_piece,
    delete_piece,
    get_piece,
    list_piece_media,
    list_user_pieces,
    list_saved_pieces,
    piece_to_dict,
    replace_piece_media,
)
from src.modules.social import social_dao
from src.modules.series import series_dao
from src.modules.bids import auction_dao, bid_dao
from src.modules.pieces import auction_sync, listing_rules, piece_state
from src.modules.catalog import piece_terms, term_requests
from src.modules.notifications import watchers


# Packaged size + weight are what couriers actually price on, and the declared value is
# needed for customs/insurance. Collected up front so ops can book a courier without going
# back to the artist for measurements.
_SHIPPING_FIELDS = (
    ("weightKg", "Package weight"),
    ("packageLengthCm", "Package length"),
    ("packageWidthCm", "Package width"),
    ("packageHeightCm", "Package height"),
)


def _current_duration_days(db, current) -> int | None:
    """The duration of the piece's running auction, if it has one.

    Lives on the Auction now, so a patch that omits auctionDurationDays still validates
    against the real value rather than silently reading None and failing the range check.
    """
    if current is None:
        return None
    auction = auction_dao.get_running_auction(db, current.id)
    return auction.duration_days if auction else None


def _resolve_listing(db, body, current, user) -> dict:
    """Validate the listing shape, merged over whatever the piece already is.

    Merging matters: a lone {"priceCents": 5000} on an auction still has to be checked
    against the auction rules. Validating only the keys present in the body is how a live
    auction could be switched to fixed-price, orphaning every bid on it.
    """
    is_for_sale = bool(body["isForSale"]) if "isForSale" in body else (
        bool(current.is_for_sale) if current is not None else False
    )
    return listing_rules.validate_listing(
        is_for_sale=is_for_sale,
        listing_type=body.get(
            "listingType", current.listing_type if current is not None else None
        ),
        price_cents=body.get(
            "priceCents", current.price_cents if current is not None else None
        ),
        auction_duration_days=body.get(
            "auctionDurationDays", _current_duration_days(db, current)
        ),
        seller_enabled=user.seller_enabled,
        seller=user,
        # Kept from the running auction when the patch leaves it out, so a new starting bid is
        # still checked against it (B16).
        reserve_cents=(
            body["reserveCents"] if "reserveCents" in body
            else auction_sync.current_reserve(db, current)
        ),
    )


def _shipping_meta(body: dict) -> dict:
    """Convelio's item type, packing and materials (Phase 8), checked against its lists."""
    from src.modules.shipping import convelio_mapper

    out = {}
    if "shippingItemType" in body:
        value = body.get("shippingItemType") or None
        if value is not None and value not in convelio_mapper.ITEM_TYPES:
            raise AppError("shippingItemType must be one of: " + ", ".join(convelio_mapper.ITEM_TYPES), 400)
        out["shipping_item_type"] = value
    if "shippingPacking" in body:
        value = body.get("shippingPacking") or None
        if value is not None and value not in convelio_mapper.PACKINGS:
            raise AppError("shippingPacking must be not_packed or wood_crated.", 400)
        out["shipping_packing"] = value
    if "shippingMaterials" in body:
        value = body.get("shippingMaterials")
        if value is not None and (not isinstance(value, list)
                                  or any(m not in convelio_mapper.MATERIALS for m in value)):
            raise AppError("shippingMaterials must be a list from: " + ", ".join(convelio_mapper.MATERIALS), 400)
        out["shipping_materials"] = value or None
    return out


def _require_shippable(body: dict, seller) -> None:
    """With Convelio on, every shipment goes through it, so a piece listed for sale needs
    what Convelio prices on — its packed size and weight — and its artist a pickup address.
    Otherwise it would be listed and then impossible to buy."""
    from src.modules.shipping import shipping_config

    if not shipping_config.enabled():
        return
    missing = [label.lower() for key, label in _SHIPPING_FIELDS if not body.get(key)]
    if seller is not None and not getattr(seller, "pickup_address_id", None):
        missing.append("pickup address (Settings, Selling)")
    if missing:
        raise AppError("To sell this piece, add its " + ", ".join(missing)
                       + ". The courier prices shipping on them.", 400)


def _validate_sale_detail_fields(body, seller=None):
    """Presentation-tier requirements for a sale listing — medium, dimensions, packaging.

    Separate from listing_rules, which owns the invariants the database also enforces.
    """
    if not body.get("isForSale"):
        return
    _require_shippable(body, seller)
    if not body.get("medium"):
        raise AppError("Medium is required for sale listings.", 400)
    if not body.get("dimensions"):
        raise AppError("Dimensions are required for sale listings.", 400)
    # Packaged shipping attrs are optional on this posting flow (Figma 2720:6711
    # Details tab has artwork W×H only). When present they still have to be
    # positive numbers so ops aren't given unusable values.
    for key, label in _SHIPPING_FIELDS:
        value = body.get(key)
        if value is None:
            continue
        try:
            if float(value) <= 0:
                raise AppError(f"{label} must be greater than zero.", 400)
        except (TypeError, ValueError):
            raise AppError(f"{label} must be a number.", 400)
    declared = body.get("declaredValueCents")
    if declared is not None:
        try:
            if int(declared) <= 0:
                raise AppError("Declared value must be greater than zero.", 400)
        except (TypeError, ValueError):
            raise AppError("Declared value must be a number.", 400)


def _extract_images(body: dict) -> list[dict]:
    """Accepts the new ordered gallery shape (`images`, or the simpler
    `mediaUrls` list) or the legacy single `mediaUrl` field — always
    returns an ordered list where index 0 is the cover. Piece flow's
    "Set your cover" step (Figma 2716:5774) sends `images` in the order the
    user dragged them into; old clients still sending a bare `mediaUrl`
    keep working unchanged."""
    images = body.get("images")
    if images:
        return [
            {
                "mediaUrl": img["mediaUrl"],
                "mediaType": img.get("mediaType", "image"),
                "mediaAspectRatio": img.get("mediaAspectRatio") or body.get("mediaAspectRatio"),
            }
            for img in images
            if img.get("mediaUrl")
        ]
    media_urls = body.get("mediaUrls")
    if media_urls:
        return [
            {
                "mediaUrl": url,
                "mediaType": body.get("mediaType", "image"),
                "mediaAspectRatio": body.get("mediaAspectRatio"),
            }
            for url in media_urls
            if url
        ]
    media_url = body.get("mediaUrl")
    if media_url:
        return [
            {
                "mediaUrl": media_url,
                "mediaType": body.get("mediaType", "image"),
                "mediaAspectRatio": body.get("mediaAspectRatio"),
            }
        ]
    return []


# Text other people read (App Store guideline 1.2: filtered before it is posted). Checked
# in _apply_details, which create and patch both run first.
_TEXT_FIELDS = (
    "title", "caption", "medium", "mediums", "materials", "styleTags", "altText", "location",
    "framingMounting", "provenance", "handlingNotes", "edition",
)


def _apply_details(body: dict, piece: Optional[Piece] = None) -> dict:
    """Normalises the Additional details, and the medium, styles and materials against their
    lists (catalog/piece_terms.py).

    One medium, from the list: `medium`, or the first of `mediums` (the old multi-pick, which
    `mediums` still mirrors as a one-item list). Up to 3 listed styles. Materials as many as
    the artist likes, brands dropped, listed ones in the list's spelling. An old app's ids
    ("oil", "expressionist") count as their new terms. On an edit ([piece]), the medium and
    styles the piece already has are accepted unchanged even when the list has since dropped
    them. Returns the keys to merge into the body.
    """
    ensure_clean_fields(body, _TEXT_FIELDS)
    out = {}
    try:
        if "medium" in body or "mediums" in body:
            medium = piece_terms.checked_medium(
                body.get("medium"), body.get("mediums") if "mediums" in body else None,
                current=piece.medium if piece is not None else None)
            out["medium"] = medium
            out["mediums"] = [medium] if medium else None
        if "styleTags" in body:
            out["styleTags"] = piece_terms.checked_styles(
                body.get("styleTags"), current=piece.style_tags if piece is not None else None)
        if "materials" in body:
            out["materials"] = piece_terms.checked_materials(body.get("materials"))
    except piece_terms.TermError as e:
        raise AppError(str(e), 400)
    if "edition" in body:
        edition = body.get("edition")
        if edition is not None and not isinstance(edition, str):
            raise AppError("edition must be text.", 400)
        edition = (edition or "").strip()
        if len(edition) > 32:
            raise AppError("edition must be 32 characters or fewer.", 400)
        out["edition"] = edition or None
    if "signed" in body:
        signed = body.get("signed")
        if signed is not None and not isinstance(signed, bool):
            raise AppError("signed must be true, false or null.", 400)
        out["signed"] = signed
    return out


def _report_own_materials(names, user, piece) -> None:
    """Materials the artist added themselves go to the team for review (the lists doc); a
    failure there never fails the save."""
    if not names:
        return
    try:
        term_requests.report_own_materials(names, username=user.username, piece_id=piece.id)
    except Exception:
        pass


def create():
    body = request.get_json() or {}
    body = {**body, **_apply_details(body)}
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        images = _extract_images(body)
        if not images:
            raise AppError("mediaUrl is required.", 400)
        for image in images:
            validate_user_media_url(user.username, image["mediaUrl"])
        listing = _resolve_listing(db, body, None, user)
        _validate_sale_detail_fields(body, seller=user)
        auction = None
        cover = images[0]
        piece = create_piece(
            db,
            user_id=user.id,
            title=(body.get("title") or "Untitled")[:200],
            media_url=cover["mediaUrl"],
            media_type=cover.get("mediaType", "image"),
            caption=body.get("caption"),
            medium=body.get("medium"),
            materials=body.get("materials"),
            style_tags=body.get("styleTags"),
            ai_disclosed=bool(body.get("aiDisclosed", False)),
            alt_text=body.get("altText"),
            is_for_sale=listing["is_for_sale"],
            listing_type=listing["listing_type"],
            price_cents=listing["price_cents"],
            currency=body.get("currency", "USD"),
            dimensions=body.get("dimensions"),
            shipping_region=body.get("shippingRegion"),
            weight_kg=body.get("weightKg"),
            package_length_cm=body.get("packageLengthCm"),
            package_width_cm=body.get("packageWidthCm"),
            package_height_cm=body.get("packageHeightCm"),
            declared_value_cents=body.get("declaredValueCents"),
            location=body.get("location"),
            media_aspect_ratio=cover.get("mediaAspectRatio"),
            year_created=body.get("yearCreated"),
            framing_mounting=body.get("framingMounting"),
            provenance=body.get("provenance"),
            handling_notes=body.get("handlingNotes"),
            edition=body.get("edition"),
            signed=body.get("signed"),
            mediums=body.get("mediums"),
            **_shipping_meta(body),
            status="draft" if body.get("status") == "draft" else "live",
            draft_step=drafts.step_from(body) if body.get("status") == "draft" else None,
        )
        if listing["listing_type"] == "auction":
            # The auction row, not the piece, owns the run. Created in draft here and opened
            # when the piece goes live, so a piece that sits in draft for a week does not
            # publish an auction that is already a week old.
            auction = auction_dao.create_auction(
                db,
                piece,
                user,
                starting_bid_cents=listing["price_cents"],
                duration_days=listing["auction_duration_days"],
                reserve_cents=listing.get("reserve_cents"),
                commit=False,
            )
            if piece.status == piece_state.LIVE:
                auction_dao.open_auction(db, auction, commit=False)
        db.commit()
        db.refresh(piece)
        replace_piece_media(db, piece.id, images)
        result = piece_to_dict(piece, media=list_piece_media(db, piece.id))
        if auction is not None:
            # The bid summary, as on the detail (BACKEND_CHANGES B21).
            result.update(bid_dao.bid_summary(db, auction, viewer_id=user.id))
        # Posted straight to the profile: followers hear about it (B12). A draft waits.
        if piece.status == piece_state.LIVE:
            watchers.artist_posted(db, user.id, "piece", piece.id)
        _report_own_materials(piece_terms.own_materials(piece.materials), user, piece)
        return result, 201
    finally:
        db.close()


def enrich_piece_dict(db, piece, viewer_id: Optional[uuid.UUID]) -> dict:
    from src.modules.posts.posts_dao import list_related_posts, post_to_dict

    base = piece_to_dict(piece, media=list_piece_media(db, piece.id))
    author = get_user_by_id(db, piece.user_id)
    base["author"] = {
        "username": author.username,
        "name": author.name,
        "profilePhotoUrl": author.image,
        "isFollowing": social_dao.user_follows(db, viewer_id, author.id) if viewer_id else False,
    }
    base["likeCount"] = social_dao.count_likes(db, "piece", piece.id)
    base["commentCount"] = social_dao.count_comments(db, "piece", piece.id)
    base["isLiked"] = social_dao.user_liked(db, "piece", piece.id, viewer_id) if viewer_id else False
    base["isSaved"] = social_dao.user_saved(db, "piece", piece.id, viewer_id) if viewer_id else False
    series = series_dao.get_series_for_piece(db, piece.id)
    base["series"] = series_dao.series_detail_dict(db, series) if series else None
    base["relatedPosts"] = [post_to_dict(p) for p in list_related_posts(db, piece.id)]
    # B26: the shows it was in, newest first ("Exhibited: Night Market, Cedars Union, Nov 2026").
    from src.modules.events.lineup_service import exhibitions_for_piece

    base["exhibitions"] = exhibitions_for_piece(db, piece.id)
    # B32: the viewer's own order for this piece (buyer or artist), for the delivery card.
    base["viewerOrder"] = _viewer_order(db, piece, viewer_id)
    if viewer_id is not None and viewer_id == piece.user_id:
        from src.modules.shipping.shipping_controller import readiness

        base["shippingReady"] = readiness(db, piece)
    # How many people saved it, for its owner only (BACKEND_CHANGES B17): never shown to anyone
    # else, so the field is left out rather than sent as null.
    if viewer_id is not None and viewer_id == piece.user_id:
        base["savesCount"] = watchers.count_savers(db, piece)
    if piece.listing_type == "auction":
        # Falling back to the settling auction is what lets a closed piece still say who won.
        # get_running_auction covers draft/live/closing only, so once the sweep closed an
        # auction this returned nothing and the detail payload carried no auction fields at
        # all — the winner could never be told they had won, and a winner whose card was
        # declined had no way to see it.
        auction = auction_dao.get_running_auction(db, piece.id) or (
            auction_dao.get_settling_auction(db, piece.id)
        )
        base.update(bid_dao.bid_summary(db, auction, viewer_id=viewer_id))
        # The run that ended, for its artist only (B38, `ArtistAuctionUnsold`): with nothing
        # running or settling the summary above is empty, and the page could not say why.
        if auction is None and viewer_id is not None and viewer_id == piece.user_id:
            from src.modules.bids import seller_view

            last = seller_view.last_auction(db, piece.id)
            if last is not None:
                base["lastAuction"] = last
    # The viewer's own bid, from any phone and after the close too (BACKEND_CHANGES B18).
    # Signed-in viewers only; the owner can't bid, so theirs is always "none".
    from src.modules.bids import my_bid

    base.update(my_bid.viewer_bid(db, piece.id, viewer_id))
    return base


def _viewer_order(db, piece, viewer_id) -> Optional[dict]:
    if viewer_id is None:
        return None
    from sqlalchemy import or_

    from src.modules.orders import orders_dao
    from src.modules.shipping import arrival
    from src.shared.models.order import Order, OrderItem
    from src.shared.models.shipment import Shipment

    order = db.execute(
        select(Order).join(OrderItem, OrderItem.order_id == Order.id)
        .where(OrderItem.piece_id == piece.id, or_(Order.buyer_id == viewer_id, Order.seller_id == viewer_id),
               Order.status.notin_(("cancelled", "failed")))
        .order_by(Order.created_at.desc()).limit(1)
    ).scalar_one_or_none()
    if order is None:
        return None
    shipment = db.execute(select(Shipment).where(Shipment.order_id == order.id)).scalar_one_or_none()
    return {
        "id": str(order.id),
        "side": "buyer" if order.buyer_id == viewer_id else "seller",
        "status": order.status,
        "deliveryType": order.delivery_type,
        "shipment": orders_dao.shipment_view(shipment),
        # Convelio arranges the pickup date with the artist by phone, so this stays empty.
        "pickupAt": None,
        # Booked with Convelio: booking date + the speed's transit time in business days,
        # {from, to, estimate: true}; the delivery date once delivered (estimate: false).
        "arrivalWindow": arrival.arrival_window(db, order, shipment),
        "onTime": None,
    }


def get_detail(piece_id: str, viewer_id: Optional[uuid.UUID] = None):
    db = SessionLocal()
    try:
        piece = get_piece(db, parse_uuid(piece_id, "Piece not found."))
        if not piece:
            raise AppError("Piece not found.", 404)
        return enrich_piece_dict(db, piece, viewer_id), 200
    finally:
        db.close()


def patch(piece_id: str):
    body = request.get_json() or {}
    ensure_clean_fields(body, _TEXT_FIELDS)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        # Locked, not a plain read: this function can now move a piece out of `live`, which
        # races the auction close sweep for the same row.
        piece = db.execute(
            select(Piece).where(Piece.id == parse_uuid(piece_id, "Piece not found.")).with_for_update()
        ).scalar_one_or_none()
        if not piece or piece.deleted_at is not None or piece.user_id != user.id:
            raise AppError("Piece not found.", 404)
        body = {**body, **_apply_details(body, piece)}
        # Compared after the commit: savers hear about a new listing or price, followers about
        # a draft going up (B12).
        before = watchers.listing_state(piece)
        if "images" in body or "mediaUrls" in body:
            images = _extract_images(body)
            if not images:
                raise AppError("At least one image is required.", 400)
            for image in images:
                validate_user_media_url(user.username, image["mediaUrl"])
            replace_piece_media(db, piece.id, images)
            cover = images[0]
            piece.media_url = cover["mediaUrl"]
            piece.media_type = cover.get("mediaType", "image")
            if cover.get("mediaAspectRatio"):
                piece.media_aspect_ratio = cover["mediaAspectRatio"]
        elif "mediaUrl" in body and body["mediaUrl"]:
            validate_user_media_url(user.username, body["mediaUrl"])
            piece.media_url = body["mediaUrl"]
            # Legacy single-image patch — also updates just the cover row so
            # the gallery and the scalar cover field never disagree.
            existing_media = list_piece_media(db, piece.id)
            if existing_media:
                existing_media[0].media_url = body["mediaUrl"]
        for attr, key in [
            ("title", "title"), ("caption", "caption"), ("medium", "medium"),
            ("alt_text", "altText"), ("shipping_region", "shippingRegion"),
            ("location", "location"),
            ("year_created", "yearCreated"), ("framing_mounting", "framingMounting"),
            ("provenance", "provenance"), ("handling_notes", "handlingNotes"),
            ("weight_kg", "weightKg"), ("package_length_cm", "packageLengthCm"),
            ("package_width_cm", "packageWidthCm"), ("package_height_cm", "packageHeightCm"),
            ("declared_value_cents", "declaredValueCents"),
            ("edition", "edition"), ("signed", "signed"), ("mediums", "mediums"),
        ]:
            if key in body:
                setattr(piece, attr, body[key])
        for attr, value in _shipping_meta(body).items():
            setattr(piece, attr, value)
        own_before = {m.lower() for m in piece_terms.own_materials(piece_terms.display_materials(piece.materials))}
        if "materials" in body:
            piece.materials = body["materials"]
        if "styleTags" in body:
            piece.style_tags = body["styleTags"]
        if "dimensions" in body:
            piece.dimensions = body["dimensions"]
        # Made with AI, from Edit (B45): it was only read when the piece was made.
        if "aiDisclosed" in body:
            piece.ai_disclosed = bool(body["aiDisclosed"])

        # Listing terms move together or not at all. Previously each field was assigned
        # independently and only `isForSale` triggered validation, so {"listingType":
        # "banana"} was accepted and a live auction could be switched to fixed-price,
        # orphaning every bid against it.
        listing = None
        if any(field in body for field in listing_rules.COMMERCIAL_FIELDS):
            listing_rules.assert_terms_editable(db, piece)
            auction_sync.assert_not_event_auction(db, piece)
            listing = _resolve_listing(db, body, piece, user)
            _validate_sale_detail_fields({**piece_to_dict(piece), **body}, seller=user)
            piece.is_for_sale = listing["is_for_sale"]
            piece.listing_type = listing["listing_type"]
            piece.price_cents = listing["price_cents"]

        if "status" in body:
            requested = (body.get("status") or "").strip().lower()
            # A whitelist, not a passthrough. reserved/sold/auction_won/deleted are driven
            # by money or by the auction closer; letting an owner set them by hand meant
            # they could hand themselves auction_won, which is the state auction_checkout
            # trusts to decide who may buy.
            if requested not in listing_rules.OWNER_DRIVEN_STATUSES:
                raise AppError(f"Status '{requested}' cannot be set directly.", 403)
            piece_state.transition_piece(db, piece, requested, commit=False)
        else:
            # Keep the clock consistent with whatever the listing fields now say, e.g. a
            # piece switched from auction to fixed must not keep a countdown.
            piece_state.apply_auction_clock(piece)
        # A draft's step and a failed publish (B33); going live clears them.
        drafts.apply_fields(piece, body)
        drafts.clear_when_live(piece)
        # The Auction row follows the listing and the status in the same commit: made, its
        # terms updated, opened, or cancelled (BACKEND_CHANGES B16).
        opened = None
        if listing is not None or "status" in body:
            opened = auction_sync.sync(db, piece, user, listing)
        db.commit()
        db.refresh(piece)
        result = piece_to_dict(piece, media=list_piece_media(db, piece.id))
        # Only the owner can PATCH, so the count goes back too: List later's "We let the [N]
        # people who saved it know" (B17).
        result["savesCount"] = watchers.count_savers(db, piece)
        watchers.after_listing_change(db, piece, before)
        if opened is not None:
            # Savers hear it is up for auction, as on create and relist (B12).
            watchers.auction_opened(db, piece, opened)
        if before.status == piece_state.DRAFT and piece.status == piece_state.LIVE:
            watchers.artist_posted(db, user.id, "piece", piece.id)
        if "materials" in body:
            added = [m for m in piece_terms.own_materials(piece.materials) if m.lower() not in own_before]
            _report_own_materials(added, user, piece)
        return result, 200
    finally:
        db.close()


def delete(piece_id: str):
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        piece = get_piece(db, parse_uuid(piece_id, "Piece not found."))
        if not piece or piece.user_id != user.id:
            raise AppError("Piece not found.", 404)
        delete_piece(db, piece)
        return {"deleted": True}, 200
    finally:
        db.close()


def list_for_user(username: str, for_sale_only: bool = False):
    db = SessionLocal()
    try:
        user = find_user_by_username(db, username.lower())
        if not user:
            raise AppError("User not found.", 404)
        viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
        if not social_dao.can_view_content(db, user, viewer_id):
            raise AppError("This account is private.", 403)
        pieces = list_user_pieces(
            db,
            user.id,
            for_sale_only=for_sale_only,
            include_drafts=viewer_id == user.id,
        )
        media_map = batch_list_piece_media(db, [p.id for p in pieces])
        result = [piece_to_dict(p, media=media_map.get(p.id, [])) for p in pieces]
        # Auction pieces carry their bid, bid count and end time (BACKEND_CHANGES B21).
        from src.modules.bids import auction_list_fields

        auction_list_fields.add_to(db, zip(pieces, result))
        # The series each piece is in, or null (B45): New series on the profile says which
        # picked pieces move from another series. Batched, as the feed (B29).
        from src.modules.feeds import feed_extras

        series = feed_extras.series_for_pieces(db, [p.id for p in pieces])
        for piece, d in zip(pieces, result):
            d["series"] = series.get(piece.id)
        return result, 200
    finally:
        db.close()


def list_saved_for_me(user_id: uuid.UUID):
    """Lightweight saved-pieces list — batched engagement, no relatedPosts/series N+1."""
    db = SessionLocal()
    try:
        pieces = list_saved_pieces(db, user_id)
        if not pieces:
            return [], 200

        piece_ids = [p.id for p in pieces]
        like_counts = social_dao.batch_like_counts(db, "piece", piece_ids)
        liked_ids = social_dao.batch_user_likes(db, "piece", piece_ids, user_id)
        media_map = batch_list_piece_media(db, piece_ids)
        author_ids = {p.user_id for p in pieces}
        authors = {
            u.id: u
            for u in db.execute(select(User).where(User.id.in_(author_ids))).scalars()
        } if author_ids else {}

        result = []
        for piece in pieces:
            base = piece_to_dict(piece, media=media_map.get(piece.id, []))
            author = authors.get(piece.user_id)
            base["author"] = {
                "username": author.username if author else None,
                "name": author.name if author else None,
                "profilePhotoUrl": author.image if author else None,
                "isFollowing": False,
            }
            base["likeCount"] = like_counts.get(piece.id, 0)
            base["commentCount"] = 0
            base["isLiked"] = piece.id in liked_ids
            base["isSaved"] = True
            base["series"] = None
            base["relatedPosts"] = []
            result.append(base)
        # Auction pieces carry their bid, bid count and end time (BACKEND_CHANGES B21).
        from src.modules.bids import auction_list_fields

        auction_list_fields.add_to(db, zip(pieces, result))
        return result, 200
    finally:
        db.close()
