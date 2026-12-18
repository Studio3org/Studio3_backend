"""User model."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, String, Boolean, Text, Float, Integer, ForeignKey
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship

from src.shared.config.database import Base


def utc_now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username = Column(String(30), unique=True, nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    password = Column(String(255), nullable=True)  # null for OAuth-only users
    image = Column(String(512), nullable=True)
    cover_photo_url = Column(String(512), nullable=True)
    bio = Column(Text, nullable=True)
    location = Column(String(255), nullable=True)
    phone = Column(String(32), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    email_verified = Column(Boolean, default=False, nullable=False)
    # "Primary interest" categorization (artist|collector|enthusiast) shown in onboarding —
    # NOT an authorization role. Admin access is is_admin below; never gate on this.
    role = Column(String(32), nullable=True)
    # Every answer to "What brings you to Studio 3?", for ranking (BACKEND_CHANGES B44); `role`
    # is the main one. Null for accounts from before: read as [role].
    roles = Column(JSONB, nullable=True)
    seller_enabled = Column(Boolean, default=False, nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    # Stripe Connect (Express) — set once the artist starts onboarding. payouts_enabled is
    # mirrored from the account.updated webhook, not trusted from a client.
    stripe_account_id = Column(String(255), nullable=True, index=True)
    stripe_payouts_enabled = Column(Boolean, default=False, nullable=False)
    # The Stripe customer this user's saved cards belong to. Required for bidding: a hold is
    # re-authorised off-session weeks later with nobody present, and a payment method has to
    # belong to a customer to be reusable at all. Added by migration 031 but missed here, so
    # ensure_customer raised AttributeError on the first real bid — invisible until now only
    # because the hold tests run in dev mode, which skips Stripe entirely.
    stripe_customer_id = Column(String(255), nullable=True, unique=True)
    # Phase 8 (B31): the studio Convelio collects sold work from. Private to the artist.
    pickup_address_id = Column(UUID(as_uuid=True),
                               ForeignKey("addresses.id", ondelete="SET NULL", use_alter=True,
                                          name="users_pickup_address_id_fkey"),
                               nullable=True)
    # Reduced commission for a specific artist, in basis points. Null = the standard
    # platform rate; set only for the client's named lower-rate tier.
    commission_bps_override = Column(Integer, nullable=True)
    # When the override stops applying (the founding-artist tier lasts 12 months, B3).
    # Null = no end date.
    commission_override_until = Column(DateTime(timezone=True), nullable=True)
    onboarding_complete = Column(Boolean, default=False, nullable=False)
    taste_preferences = Column(JSONB, nullable=True)  # {mediums, styles, themes}
    last_username_change_at = Column(DateTime(timezone=True), nullable=True)
    pronouns = Column(String(50), nullable=True)
    website = Column(String(500), nullable=True)
    instagram = Column(String(100), nullable=True)
    twitter = Column(String(100), nullable=True)
    # Free-text "primary discipline" shown on the profile (e.g. "Digital Art") — UI-suggested
    # presets, not an enforced enum, same convention as pronouns above.
    category = Column(String(50), nullable=True)
    tags = Column(JSONB, nullable=True)  # list[str], up to 8 — discipline/style keywords
    # Up to 3 mediums shown under the username, in order (BACKEND_CHANGES B31). Not the
    # sign-up taste in taste_preferences.mediums.
    profile_mediums = Column(JSONB, nullable=True)
    # The owner hides their Collection from everyone else (BACKEND_CHANGES B34).
    collection_private = Column(Boolean, default=False, server_default="false", nullable=False)
    # "Magnum opus" banner: a manually-pinned piece/post, or an auto-selection rule
    # computed at read time (no cron exists to materialize this — see user_serializers.py).
    banner_target_type = Column(String(16), nullable=True)  # piece|post
    banner_target_id = Column(UUID(as_uuid=True), nullable=True)
    banner_auto_rule = Column(String(16), default="none", nullable=False)  # most_saved|most_recent|none
    message_permission = Column(String(16), default="everyone", nullable=False)  # everyone|following|no_one
    profile_visibility = Column(String(16), default="public", nullable=False)  # public|private
    notification_preferences = Column(JSONB, nullable=True)  # {push: {...}, dailyDigest: {...}}
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )
    # Account deletion anonymizes the row rather than removing it — orders.buyer_id/seller_id
    # cascade-delete on a hard delete, which would erase the other party's order history too.
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    # Deactivate / delete with 30 days to come back (Instagram-style, 18 Dec 2026). While
    # hidden_at is set the account, its content and its social footprint are hidden from
    # everyone (src/modules/user/account_hiding.py); nothing is erased until day 30.
    account_state = Column(String(24), nullable=False, default="active", server_default="active")
    hidden_at = Column(DateTime(timezone=True), nullable=True)
    deactivated_at = Column(DateTime(timezone=True), nullable=True)  # last deactivation (once a week)
    deletion_scheduled_for = Column(DateTime(timezone=True), nullable=True)
    leave_reason = Column(String(32), nullable=True)
    # A seller who left: {"pieceIds": [...]} — what was for sale then, for "Put back on sale?".
    seller_return = Column(JSONB, nullable=True)
    # Day 30 (account_purge): the 3-day reminder, what is left to clean up after the delete
    # (a Stripe account or customer, media; retried daily and listed in admin), and when the
    # clean-up finished.
    deletion_reminded_at = Column(DateTime(timezone=True), nullable=True)
    purge_pending = Column(JSONB, nullable=True)
    purge_finished_at = Column(DateTime(timezone=True), nullable=True)
    # Terms of Use / EULA acceptance (App Store guideline 1.2). Null for accounts that
    # predate the terms — the client prompts those to accept before they can keep posting.
    terms_accepted_at = Column(DateTime(timezone=True), nullable=True)
    terms_version = Column(String(16), nullable=True)
    # Which Privacy Policy they agreed to at the same moment (BACKEND_CHANGES B30).
    privacy_version = Column(String(16), nullable=True)
    # Appearance. Null means light (the default for accounts that never chose).
    # Only "light" and "dark" are stored; the client treats null as light.
    theme_preference = Column(String(8), nullable=True)

    accounts = relationship("Account", back_populates="user", cascade="all, delete-orphan")
    sessions = relationship("Session", back_populates="user", cascade="all, delete-orphan")
    refresh_tokens = relationship(
        "RefreshToken", back_populates="user", cascade="all, delete-orphan"
    )
    password_reset_tokens = relationship(
        "PasswordResetToken", back_populates="user", cascade="all, delete-orphan"
    )
    username_history = relationship(
        "UsernameHistory", backref="user", cascade="all, delete-orphan"
    )
