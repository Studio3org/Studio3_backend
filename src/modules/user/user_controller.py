"""User profile, onboarding, seller, username change."""
import uuid

from flask import request, g

from src.shared.config.database import SessionLocal
from src.shared.constants import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from src.shared.storage.s3_service import validate_user_media_url, migrate_user_prefix
from src.shared.username.claim import change_username
from src.shared.username.constants import RATE_USERNAME_CHANGE_PER_USER
from src.shared.moderation.text_filter import ensure_clean, ensure_clean_fields
from src.shared.utils.app_error import AppError
from src.shared.utils.rate_limit import rate_limit_user
from src.modules.auth.auth_dao import find_user_by_username_or_history
from src.modules.user.user_dao import get_user_by_id, update_user_fields
from src.modules.user.user_serializers import user_to_dict
from src.modules.pieces.pieces_dao import list_user_pieces, get_piece
from src.modules.social import social_dao
from src.modules.social import block_dao
from src.modules.user import device_dao, onboarding_roles, profile_extras


def _resolve_target_owner(db, target_type: str, target_id: str):
    from src.modules.posts.posts_dao import get_post

    try:
        tid = uuid.UUID(target_id)
    except (ValueError, TypeError):
        return None
    if target_type == "piece":
        piece = get_piece(db, tid)
        return piece.user_id if piece else None
    if target_type == "post":
        post = get_post(db, tid)
        return post.user_id if post else None
    return None


def get_me():
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if not user:
            raise AppError("User not found.", 404)
        data = user_to_dict(db, user, viewer_id=user.id)
        data["upcomingEvent"] = _upcoming_event(db, user.id, user.id)
        return data, 200
    finally:
        db.close()


def _upcoming_event(db, user_id, viewer_id):
    """The profile's Upcoming show card (BACKEND_CHANGES B27), or None."""
    from src.modules.events.events_controller import upcoming_event_card

    return upcoming_event_card(db, user_id, viewer_id)


def accept_terms():
    """Record that the signed-in account agreed to the current Terms of Use / EULA.

    For accounts that signed up before the terms existed, or whose recorded version is older
    than CURRENT_TERMS_VERSION — the client shows the terms and calls this on "I agree".
    """
    from datetime import datetime, timezone

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if not user:
            raise AppError("User not found.", 404)
        user.terms_accepted_at = datetime.now(timezone.utc)
        user.terms_version = CURRENT_TERMS_VERSION
        user.privacy_version = CURRENT_PRIVACY_VERSION
        db.commit()
        db.refresh(user)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


# Profile text other people read (App Store guideline 1.2: filtered before it is saved).
_PROFILE_TEXT_FIELDS = (
    "name", "bio", "location", "pronouns", "website", "instagram", "twitter", "category", "tags",
    "profileMediums",
)


def patch_me():
    body = request.get_json() or {}
    ensure_clean_fields(body, _PROFILE_TEXT_FIELDS)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if not user:
            raise AppError("User not found.", 404)
        fields = {}
        if "name" in body:
            name = (body.get("name") or "").strip()
            if not name:
                raise AppError("Name is required.", 400)
            fields["name"] = name
        if "bio" in body:
            bio = body.get("bio")
            if bio and len(bio) > 250:
                raise AppError("Bio must be 250 characters or fewer.", 400)
            fields["bio"] = bio
        if "location" in body:
            fields["location"] = body.get("location")
        if "phone" in body:
            fields["phone"] = (body.get("phone") or "").strip() or None
        if "pronouns" in body:
            fields["pronouns"] = body.get("pronouns")
        if "website" in body:
            website = (body.get("website") or "").strip() or None
            if website and len(website) > 500:
                raise AppError("Website must be 500 characters or fewer.", 400)
            fields["website"] = website
        if "instagram" in body:
            instagram = (body.get("instagram") or "").strip().lstrip("@") or None
            if instagram and len(instagram) > 100:
                raise AppError("Instagram handle must be 100 characters or fewer.", 400)
            fields["instagram"] = instagram
        if "twitter" in body:
            twitter = (body.get("twitter") or "").strip().lstrip("@") or None
            if twitter and len(twitter) > 100:
                raise AppError("Twitter/X handle must be 100 characters or fewer.", 400)
            fields["twitter"] = twitter
        if "category" in body:
            category = (body.get("category") or "").strip() or None
            if category and len(category) > 50:
                raise AppError("Category must be 50 characters or fewer.", 400)
            fields["category"] = category
        if "tags" in body:
            tags = body.get("tags") or []
            if not isinstance(tags, list) or len(tags) > 8 or any(not isinstance(t, str) for t in tags):
                raise AppError("tags must be a list of at most 8 strings.", 400)
            fields["tags"] = [t.strip().lstrip("#") for t in tags if t.strip()]
        if "profileMediums" in body:
            fields["profile_mediums"] = profile_extras.clean_profile_mediums(body.get("profileMediums"))
        if "collectionPrivate" in body:
            fields["collection_private"] = profile_extras.clean_collection_private(body.get("collectionPrivate"))
        if "mediums" in body:
            taste = dict(user.taste_preferences or {})
            taste["mediums"] = body.get("mediums") or []
            fields["taste_preferences"] = taste
        if "profilePhotoUrl" in body:
            url = body.get("profilePhotoUrl")
            if url:
                validate_user_media_url(user.username, url)
            fields["image"] = url
        if "coverPhotoUrl" in body:
            url = body.get("coverPhotoUrl")
            if url:
                validate_user_media_url(user.username, url)
            fields["cover_photo_url"] = url
        if "latitude" in body or "longitude" in body:
            lat, lng = body.get("latitude"), body.get("longitude")
            if (lat is None) != (lng is None):
                raise AppError("Both latitude and longitude are required together.", 400)
            fields["latitude"] = lat
            fields["longitude"] = lng
        if "bannerTargetType" in body or "bannerTargetId" in body:
            target_type = body.get("bannerTargetType")
            target_id = body.get("bannerTargetId")
            if target_type is None and target_id is None:
                fields["banner_target_type"] = None
                fields["banner_target_id"] = None
            else:
                if target_type not in ("piece", "post") or not target_id:
                    raise AppError("bannerTargetType must be 'piece' or 'post' with a bannerTargetId.", 400)
                owner_id = _resolve_target_owner(db, target_type, target_id)
                if owner_id != user.id:
                    raise AppError(f"{target_type.capitalize()} not found.", 404)
                fields["banner_target_type"] = target_type
                fields["banner_target_id"] = uuid.UUID(target_id)
        if "bannerAutoRule" in body:
            rule = body.get("bannerAutoRule")
            if rule not in ("most_saved", "most_recent", "none"):
                raise AppError("bannerAutoRule must be one of: most_saved, most_recent, none.", 400)
            fields["banner_auto_rule"] = rule
        if "messagePermission" in body:
            perm = body.get("messagePermission")
            if perm not in ("everyone", "following", "no_one"):
                raise AppError("messagePermission must be one of: everyone, following, no_one.", 400)
            fields["message_permission"] = perm
        if "profileVisibility" in body:
            visibility = body.get("profileVisibility")
            if visibility not in ("public", "private"):
                raise AppError("profileVisibility must be 'public' or 'private'.", 400)
            fields["profile_visibility"] = visibility
        if "themePreference" in body:
            theme = body.get("themePreference")
            if theme not in ("light", "dark"):
                raise AppError("themePreference must be 'light' or 'dark'.", 400)
            fields["theme_preference"] = theme
        going_public = (fields.get("profile_visibility") == "public"
                        and user.profile_visibility == "private")
        user = update_user_fields(db, user, **fields)
        if going_public:
            # B34: everyone waiting is accepted once and told (SettingsFollowRequests).
            from src.modules.user import account_rules

            account_rules.approve_waiting_followers(db, user)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def patch_username():
    rate_limit_user("username_change", g.user["id"], RATE_USERNAME_CHANGE_PER_USER, 3600)
    body = request.get_json() or {}
    new_username = (body.get("username") or "").strip()
    if not new_username:
        raise AppError("Username is required.", 400)

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if not user:
            raise AppError("User not found.", 404)
        old_username = user.username
        user = change_username(db, user, new_username)
        if old_username != user.username:
            migrate_user_prefix(db, user.id, old_username, user.username)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def get_public_profile(username: str):
    db = SessionLocal()
    try:
        user, is_redirect = find_user_by_username_or_history(db, username.lower())
        if not user:
            raise AppError("User not found.", 404)
        viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None

        if viewer_id and block_dao.is_blocked_either_way(db, viewer_id, user.id):
            raise AppError("User not found.", 404)

        is_owner = viewer_id == user.id
        is_follower = social_dao.user_follows(db, viewer_id, user.id) if viewer_id else False
        if user.profile_visibility == "private" and not is_owner and not is_follower:
            # Locked profile header only — pieces/posts/series grids are gated separately
            # in each list endpoint via social_dao.can_view_content().
            is_pending = social_dao.has_pending_request(db, viewer_id, user.id) if viewer_id else False
            # `ProfilePrivate` (B36): the header stays visible; pieces, Scenes and Collection don't.
            from src.modules.orders import orders_dao
            from src.modules.user import collected

            return profile_extras.locked_header(
                user,
                is_pending=is_pending,
                following_count=social_dao.count_following(db, user.id),
                collected_count=orders_dao.count_buyer_collected(db, user.id),
                artists_count=collected.count_artists(db, user.id),
                saves_count=social_dao.count_user_saves(db, user.id),
            ), 200

        data = user_to_dict(db, user, include_private=False, viewer_id=viewer_id)
        data["upcomingEvent"] = _upcoming_event(db, user.id, viewer_id)
        if is_redirect:
            data["redirectToUsername"] = user.username
        if not is_owner:
            data["followRequestPending"] = (
                social_dao.has_pending_request(db, viewer_id, user.id) if viewer_id else False
            )
        return data, 200
    finally:
        db.close()


def patch_role():
    # One or more answers (B44): `roles` kept, `role` the main one.
    role, roles = onboarding_roles.resolve(request.get_json() or {})
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        user = update_user_fields(db, user, role=role, roles=roles)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def onboarding_preferences():
    body = request.get_json() or {}
    mediums = body.get("mediums") or []
    styles = body.get("styles") or []
    themes = body.get("themes") or []
    if len(mediums) < 3 or len(styles) < 3 or len(themes) < 3:
        raise AppError("Select at least 3 mediums, 3 styles, and 3 themes.", 400)
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        user = update_user_fields(
            db,
            user,
            taste_preferences={"mediums": mediums, "styles": styles, "themes": themes},
        )
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def onboarding_photos():
    body = request.get_json() or {}
    if body.get("skip"):
        return get_me()
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        fields = {}
        if body.get("profilePhotoUrl"):
            validate_user_media_url(user.username, body["profilePhotoUrl"])
            fields["image"] = body["profilePhotoUrl"]
        if body.get("coverPhotoUrl"):
            validate_user_media_url(user.username, body["coverPhotoUrl"])
            fields["cover_photo_url"] = body["coverPhotoUrl"]
        if fields:
            user = update_user_fields(db, user, **fields)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def onboarding_complete():
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if not user.role:
            raise AppError("Set your role before completing onboarding.", 400)
        # No taste needed any more (B43, testing fix #14): sign up has no taste step.
        user = update_user_fields(db, user, onboarding_complete=True)
        return user_to_dict(db, user, viewer_id=user.id), 200
    finally:
        db.close()


def seller_enable():
    body = request.get_json() or {}
    location = (body.get("location") or "").strip()
    if not location and not body.get("useProfileLocation"):
        raise AppError("Seller location is required.", 400)
    ensure_clean(location, "location")
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        if body.get("useProfileLocation") and user.location:
            location = user.location
        user = update_user_fields(db, user, seller_enabled=True, location=location or user.location)
        return {"sellerEnabled": True, "location": user.location}, 200
    finally:
        db.close()


def seller_disable():

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        # B34 (Phase 6): listings and auctions nobody has bid on come down (the pieces stay,
        # not for sale); refused only while an auction has bids or a sale is going through.
        from src.modules.user import account_rules

        blockers = account_rules.selling_off_blockers(db, user)
        if blockers:
            raise AppError(blockers[0], 409)
        user = update_user_fields(db, user, seller_enabled=False)
        # Not the defensive no-op it was once assumed to be: the pre-check above only looks
        # at in-progress *orders*, so a live auction with bids reaches here. It has to be
        # cancelled properly — holds released, bidders told — not silently delisted.
        from src.modules.bids.auction_cancellation import REASON_SELLER_DEACTIVATED
        from src.modules.pieces import listing_service

        result = listing_service.delist_all_for_seller(
            db, user.id, reason=REASON_SELLER_DEACTIVATED
        )
        return {"sellerEnabled": False, **result}, 200
    finally:
        db.close()


def seller_status():
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        return {"sellerEnabled": user.seller_enabled, "location": user.location}, 200
    finally:
        db.close()


def commission_quote():
    """What the seller keeps on a hypothetical sale, at their own rate.

    The app cannot work this out itself: the rate is per-seller (the reduced tier is a
    property of the artist, not the listing) and inclusive of processing fees, so any
    client-side arithmetic would drift from what checkout actually books. One server answer,
    used for the "you'll receive" line on the listing form.
    """
    from flask import request

    from src.shared.config import commission as commission_policy

    raw_price = request.args.get("priceCents")
    try:
        price_cents = int(raw_price)
    except (TypeError, ValueError):
        raise AppError("priceCents is required and must be a whole number of cents.", 400) from None
    if price_cents < 0:
        raise AppError("priceCents cannot be negative.", 400)

    sale_kind = (request.args.get("saleKind") or commission_policy.SALE_ART).strip().lower()
    if sale_kind not in commission_policy.SALE_KINDS:
        raise AppError(
            f"saleKind must be one of: {', '.join(commission_policy.SALE_KINDS)}.", 400
        )

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        bps = commission_policy.resolve_bps(user, sale_kind)
        commission = commission_policy.commission_cents(price_cents, bps)
        return {
            "priceCents": price_cents,
            "saleKind": sale_kind,
            "commissionBps": bps,
            "commissionCents": commission,
            # What the seller actually receives. Commission comes out of the price, never on
            # top of it, so this is always less than priceCents.
            "netCents": price_cents - commission,
            # True when this seller's own rate is below the standard one (the founding-artist
            # tier), so the listing form can name it without knowing the standard rate.
            "reducedRate": bps < commission_policy.default_bps(sale_kind),
            # When that reduced rate ends (the founding-artist tier lasts 12 months, B3), or
            # null when it has no end date or there is no reduced rate.
            "reducedRateUntil": (
                user.commission_override_until.isoformat()
                if bps < commission_policy.default_bps(sale_kind) and user.commission_override_until
                else None
            ),
            # False means this sale is too small for the commission to cover processing.
            # Surfaced so a host pricing a cheap ticket finds out now, not at reconciliation.
            "coversProcessingFee": commission_policy.covers_stripe_fee(price_cents, bps),
            "breakEvenCents": commission_policy.break_even_cents(bps),
        }, 200
    finally:
        db.close()


def seller_analytics():
    from src.modules.orders import orders_dao
    from src.modules.inquiries import inquiries_dao

    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        piece_ids = [p.id for p in list_user_pieces(db, user.id)]
        return {
            "savesCount": social_dao.count_saves_for_targets(db, "piece", piece_ids),
            "likesCount": social_dao.count_likes_for_targets(db, "piece", piece_ids),
            "inquiriesCount": inquiries_dao.count_seller_inquiries(db, user.id),
            "salesCount": orders_dao.count_seller_sales(db, user.id),
            "period": "all_time",
        }, 200
    finally:
        db.close()


ALLOWED_PLATFORMS = ("ios", "android", "web")


def register_device():
    body = request.get_json() or {}
    platform = (body.get("platform") or "").strip().lower()
    push_token = (body.get("pushToken") or "").strip()
    if platform not in ALLOWED_PLATFORMS:
        raise AppError(f"platform must be one of: {', '.join(ALLOWED_PLATFORMS)}", 400)
    if not push_token:
        raise AppError("pushToken is required.", 400)
    db = SessionLocal()
    try:
        device_dao.upsert_device(db, uuid.UUID(g.user["id"]), platform, push_token)
        return {"registered": True}, 200
    finally:
        db.close()


EARTH_RADIUS_KM = 6371.0


def nearby_users():
    from sqlalchemy import func, select
    from src.shared.models.user import User

    try:
        lat = float(request.args["lat"])
        lng = float(request.args["lng"])
    except (KeyError, ValueError):
        raise AppError("lat and lng query params are required.", 400)
    radius_km = float(request.args.get("radiusKm", 50))
    limit = min(int(request.args.get("limit", 20)), 50)

    db = SessionLocal()
    try:
        viewer_id = uuid.UUID(g.user["id"]) if getattr(g, "user", None) else None
        # Haversine via Postgres native trig functions — no PostGIS extension available
        # on this instance. Full-table scan (the expression isn't index-usable); fine at
        # hundreds/low-thousands of sellers. If this becomes slow, add a bounding-box
        # pre-filter on indexed lat/lng ranges before this, or migrate to real PostGIS.
        distance_expr = (
            EARTH_RADIUS_KM
            * func.acos(
                func.cos(func.radians(lat))
                * func.cos(func.radians(User.latitude))
                * func.cos(func.radians(User.longitude) - func.radians(lng))
                + func.sin(func.radians(lat)) * func.sin(func.radians(User.latitude))
            )
        ).label("distance_km")

        q = (
            select(User, distance_expr)
            .where(User.latitude.is_not(None), User.longitude.is_not(None), User.seller_enabled.is_(True))
            .where(User.hidden_at.is_(None))
            .where(distance_expr <= radius_km)
            .order_by(distance_expr.asc())
            .limit(limit)
        )
        rows = db.execute(q).all()
        items = []
        for user, distance_km in rows:
            data = user_to_dict(db, user, include_private=False, viewer_id=viewer_id)
            data["distanceKm"] = round(distance_km, 1)
            items.append(data)
        return {"items": items}, 200
    finally:
        db.close()


def unregister_device():
    body = request.get_json() or {}
    push_token = (body.get("pushToken") or "").strip()
    if not push_token:
        raise AppError("pushToken is required.", 400)
    db = SessionLocal()
    try:
        device_dao.delete_device_by_token(db, push_token)
        return {"registered": False}, 200
    finally:
        db.close()


DEFAULT_NOTIFICATION_PREFERENCES = {
    "push": {"follow": True, "like": True, "save": True, "comment": True, "inquiry": True, "message": True, "purchase": True},
    "dailyDigest": {"enabled": False, "time": "09:00"},
    # Saves and follows: one push each ("instant", the default since 11 Dec) or one a day
    # ("daily", for whoever chooses it). Kept beside `push`, not in it: clients read every
    # `push` value as a boolean.
    "savesAndFollowsMode": "instant",
}


def update_notification_preferences():
    """Partial update, deep-merged into the existing JSONB blob (same shape/merge convention
    as the `mediums` alias into taste_preferences — see patch_me()).

    Note: dailyDigest is a stored setting only — no scheduled job reads/sends it yet. No task
    scheduler exists in this codebase (same category of decision as the push-queue question
    declined earlier); this just persists the preference for when that lands."""
    body = request.get_json() or {}
    db = SessionLocal()
    try:
        user = get_user_by_id(db, uuid.UUID(g.user["id"]))
        current = user.notification_preferences or DEFAULT_NOTIFICATION_PREFERENCES
        merged = {**DEFAULT_NOTIFICATION_PREFERENCES, **current}

        if "push" in body:
            if not isinstance(body["push"], dict):
                raise AppError("push must be an object of type -> boolean.", 400)
            merged["push"] = {**merged.get("push", {}), **body["push"]}
        if "dailyDigest" in body:
            if not isinstance(body["dailyDigest"], dict):
                raise AppError("dailyDigest must be an object.", 400)
            merged["dailyDigest"] = {**merged.get("dailyDigest", {}), **body["dailyDigest"]}
        if "savesAndFollowsMode" in body:
            if body["savesAndFollowsMode"] not in ("daily", "instant"):
                raise AppError('savesAndFollowsMode must be "daily" or "instant".', 400)
            merged["savesAndFollowsMode"] = body["savesAndFollowsMode"]

        user = update_user_fields(db, user, notification_preferences=merged)
        return {"notificationPreferences": user.notification_preferences}, 200
    finally:
        db.close()
