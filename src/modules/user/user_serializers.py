"""User API serializers."""
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from src.shared.constants import CURRENT_TERMS_VERSION
from src.shared.models.user import User
from src.shared.username.constants import USERNAME_CHANGE_COOLDOWN_DAYS


def can_change_username(user: User) -> bool:
    if not user.last_username_change_at:
        return True
    next_allowed = user.last_username_change_at + timedelta(days=USERNAME_CHANGE_COOLDOWN_DAYS)
    return datetime.now(timezone.utc) >= next_allowed


def _compute_banner(db: Session, user: User) -> Optional[dict]:
    """Resolve the profile's "magnum opus" banner — either a manually-pinned piece/post,
    or one computed at read time per banner_auto_rule. No cron job materializes this;
    it's cheap enough to compute per profile read (same tradeoff as the haversine "near me"
    query — simplicity over pre-computation, revisit only if it becomes a hot path)."""
    from src.modules.pieces.pieces_dao import list_user_pieces, get_piece
    from src.modules.posts.posts_dao import list_user_posts, get_post
    from src.modules.social import social_dao

    if user.banner_target_type and user.banner_target_id:
        if user.banner_target_type == "piece":
            piece = get_piece(db, user.banner_target_id)
            if piece and piece.user_id == user.id:
                return {"targetType": "piece", "targetId": str(piece.id), "mediaUrl": piece.media_url}
        elif user.banner_target_type == "post":
            post = get_post(db, user.banner_target_id)
            if post and post.user_id == user.id:
                return {"targetType": "post", "targetId": str(post.id), "mediaUrl": post.media_url}
        return None  # manually pinned target no longer exists/owned — fall through to no banner

    if user.banner_auto_rule == "none":
        return None

    pieces = list_user_pieces(db, user.id)
    posts = list_user_posts(db, user.id)
    if not pieces and not posts:
        return None

    if user.banner_auto_rule == "most_recent":
        candidates = [("piece", p.id, p.media_url, p.created_at) for p in pieces] + [
            ("post", p.id, p.media_url, p.created_at) for p in posts
        ]
        best = max(candidates, key=lambda c: c[3])
        return {"targetType": best[0], "targetId": str(best[1]), "mediaUrl": best[2]}

    if user.banner_auto_rule == "most_saved":
        piece_saves = social_dao.batch_save_counts(db, "piece", [p.id for p in pieces])
        post_saves = social_dao.batch_save_counts(db, "post", [p.id for p in posts])
        candidates = [("piece", p.id, p.media_url, piece_saves.get(p.id, 0)) for p in pieces] + [
            ("post", p.id, p.media_url, post_saves.get(p.id, 0)) for p in posts
        ]
        best = max(candidates, key=lambda c: c[3])
        if best[3] == 0:
            return None  # nothing saved yet — don't show an arbitrary pick as "most saved"
        return {"targetType": best[0], "targetId": str(best[1]), "mediaUrl": best[2]}

    return None


def user_to_dict(
    db: Session, user: User, include_private: bool = True, viewer_id: Optional[uuid.UUID] = None
) -> dict:
    from src.modules.social import social_dao
    from src.modules.pieces.pieces_dao import list_user_pieces, list_saved_pieces, piece_to_dict
    from src.modules.orders import orders_dao

    data = {
        "username": user.username,
        "name": user.name,
        "profilePhotoUrl": user.image,
        "coverPhotoUrl": user.cover_photo_url,
        "bio": user.bio,
        "location": user.location,
        "pronouns": user.pronouns,
        "website": user.website,
        "instagram": user.instagram,
        "twitter": user.twitter,
        "category": user.category,
        "tags": user.tags or [],
        "mediums": (user.taste_preferences or {}).get("mediums", []),
        # Under the username, in order (B31).
        "profileMediums": list(user.profile_mediums or []),
        "role": user.role,
        "sellerEnabled": user.seller_enabled,
        "onboardingComplete": user.onboarding_complete,
        "banner": _compute_banner(db, user),
    }

    data["followersCount"] = social_dao.count_followers(db, user.id)
    data["followingCount"] = social_dao.count_following(db, user.id)
    data["piecesCount"] = len(list_user_pieces(db, user.id))
    data["savesCount"] = social_dao.count_user_saves(db, user.id)
    data["collectedCount"] = orders_dao.count_buyer_collected(db, user.id)
    # The collector's "artists" stat (`ProfileCollector`).
    from src.modules.user import collected

    data["artistsCount"] = collected.count_artists(db, user.id)
    data["isFollowing"] = social_dao.user_follows(db, viewer_id, user.id) if viewer_id else False

    # Flutter client documented fallback aliases (see BACKEND_API_README.md)
    data["following"] = data["followingCount"]
    data["followers"] = data["followersCount"]
    data["pieces"] = data["piecesCount"]
    data["saves"] = data["savesCount"]
    data["collected"] = data["collectedCount"]
    data["isSeller"] = data["sellerEnabled"]

    if include_private:
        saved = list_saved_pieces(db, user.id)[:20]
        saved_pieces = [piece_to_dict(p) for p in saved]
        # Auction pieces carry their bid, bid count and end time (BACKEND_CHANGES B21).
        from src.modules.bids import auction_list_fields

        auction_list_fields.add_to(db, zip(saved, saved_pieces))
        data.update(
            {
                "email": user.email,
                "phone": user.phone,
                # Private on purpose: only ever sent to the account itself, so the admin
                # console is not discoverable by looking at somebody else's profile. It
                # decides whether to *show* the console — every admin route re-checks the
                # flag server-side, so a client that lies about it gains nothing.
                "isAdmin": bool(user.is_admin),
                "emailVerified": user.email_verified,
                "lastUsernameChangeAt": user.last_username_change_at.isoformat() if user.last_username_change_at else None,
                "canChangeUsername": can_change_username(user),
                "tastePreferences": user.taste_preferences,
                # Every answer to "What brings you" (B44); [role] for accounts from before.
                "roles": list(user.roles) if user.roles is not None else ([user.role] if user.role else []),
                "savedPieces": saved_pieces,
                "bannerTargetType": user.banner_target_type,
                "bannerTargetId": str(user.banner_target_id) if user.banner_target_id else None,
                "bannerAutoRule": user.banner_auto_rule,
                "messagePermission": user.message_permission,
                "profileVisibility": user.profile_visibility,
                "collectionPrivate": bool(user.collection_private),
                "notificationPreferences": user.notification_preferences,
                "termsAcceptedAt": user.terms_accepted_at.isoformat() if user.terms_accepted_at else None,
                "termsVersion": user.terms_version,
                "privacyVersion": user.privacy_version,
                "currentTermsVersion": CURRENT_TERMS_VERSION,
                # Null until the user picks one. Clients treat null as light.
                "themePreference": user.theme_preference,
            }
        )
        data["saved"] = saved_pieces
        # Deactivate / delete (18 Dec 2026): accountState, deletionScheduledFor,
        # canDeactivateAt, and sellerReturn while "Keep selling?" is still to be asked.
        from src.modules.user.account_lifecycle import state_dict

        data.update(state_dict(user))
    return data


def auth_user_dict(user: User) -> dict:
    """The account's own fields the apps keep for the signed-in session (the app's `AuthUser`
    and theme), for a token refresh.

    Refresh used to send the whole profile (`user_to_dict`): follower, following, piece
    (every piece loaded to count them), save, collected and artist counts, the banner and
    20 saved pieces with their auctions. That was ~10 queries on every refresh, which the
    app throws away. Every field here is spelled as `user_to_dict` spells it, so a client
    reading either gets the same answer."""
    from src.modules.user.account_lifecycle import state_dict

    return {
        "username": user.username,
        "name": user.name,
        "profilePhotoUrl": user.image,
        "email": user.email,
        "emailVerified": user.email_verified,
        "onboardingComplete": user.onboarding_complete,
        "role": user.role,
        "roles": list(user.roles) if user.roles is not None else ([user.role] if user.role else []),
        "sellerEnabled": user.seller_enabled,
        "isSeller": user.seller_enabled,
        "isAdmin": bool(user.is_admin),
        "termsAcceptedAt": user.terms_accepted_at.isoformat() if user.terms_accepted_at else None,
        "termsVersion": user.terms_version,
        "privacyVersion": user.privacy_version,
        "currentTermsVersion": CURRENT_TERMS_VERSION,
        "themePreference": user.theme_preference,
        **state_dict(user),
    }
